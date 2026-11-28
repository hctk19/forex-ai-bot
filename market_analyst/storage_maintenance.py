"""Bound diagnostic growth and recover disk space without deleting trading history."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import gzip
import lzma
import logging
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile

LOG = logging.getLogger(__name__)
MIB = 1024 * 1024
# Only reproducible diagnostics are capped. Trades, events, notifications,
# signal links, broker budgets and canonical candle history are never pruned.
DIAGNOSTICS = {
    'no_signal_scan_diagnostics': ('created_at', 576),
    'signal_pipeline_scans': ('created_at', 1440),
    'v3_market_group_scans': ('at', 288),
    'v3_family_diagnostics': ('at', 72000),
    'v3_paper_reviews': ('at', 500),
    'v3_agent_team_sessions': ('at', 500),
    'v3_research_observations': ('at', 72000),
    'v3_research_meetings': ('at', 192),
    'v3_agent_research_notes': ('at', 4000),
    'entry_observations': ('at', 450000),
}
LANE_DUPLICATES = ('v3_market_group_scans', 'v3_agent_team_sessions',
                   'v3_research_observations', 'v3_research_meetings',
                   'v3_agent_research_notes', 'v3_family_diagnostics')
_last_run = {}
RECOVERY_SUFFIX = '.storage-recovery.gz'


def _sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _verified_database(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise sqlite3.DatabaseError('Storage recovery integrity check failed')


def _restore_backup(backup, path):
    """Keep a verified persistent recovery copy throughout replacement and retry."""
    with tempfile.TemporaryDirectory(prefix='forex-recovery-') as temporary:
        decoded = Path(temporary) / 'verified.db'
        # gzip verifies its CRC and length before the original is touched.
        with backup.open('rb') as header:
            decoder = lzma.open if header.read(6) == b'\xfd7zXZ\x00' else gzip.open
        with decoder(backup, 'rb') as source, decoded.open('wb') as target:
            shutil.copyfileobj(source, target)
        _verified_database(decoded)
        required = decoded.stat().st_size
        destination = path.with_name(path.name + '.storage-next')
        if destination.is_symlink():
            raise OSError('Refusing symlink storage recovery output')
        if destination.exists():
            # A killed restore may leave only a partial output. The sealed,
            # verified recovery backup remains authoritative.
            destination.unlink()
        reclaimable = path.stat().st_size if path.exists() else 0
        if shutil.disk_usage(path.parent).free + reclaimable < required + 1024 * 1024:
            raise OSError('Insufficient room to restore verified storage backup')
        # This is only entered at startup, before any provider/status connection.
        # A sealed backup on the SAME persistent volume is already authoritative.
        if path.exists():
            path.unlink()
        for suffix in ('-wal', '-shm'):
            sidecar = Path(str(path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        try:
            with decoded.open('rb') as source, destination.open('wb') as target:
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
            _verified_database(destination)
            os.replace(destination, path)
            _sync_directory(path.parent)
            backup.unlink()
            _sync_directory(path.parent)
            LOG.info('STORAGE_RECOVERY_RESTORED | file=%s | bytes=%s | protected_history=true', path.name, required)
        finally:
            if destination.exists():
                destination.unlink()


def recover_pending(root):
    for pending in root.glob('*' + RECOVERY_SUFFIX + '.pending'):
        source = pending.with_name(pending.name[:-len(RECOVERY_SUFFIX + '.pending')])
        sealed = pending.with_name(pending.name[:-len('.pending')])
        if not pending.is_symlink() and (source.is_file() or sealed.is_file()):
            pending.unlink()
    for backup in sorted(root.glob('*' + RECOVERY_SUFFIX)):
        if backup.is_symlink():
            raise OSError('Refusing symlink storage recovery')
        path = backup.with_name(backup.name[:-len(RECOVERY_SUFFIX)])
        if path.suffix not in {'.db', '.sqlite3'} or path.is_symlink():
            raise OSError('Invalid storage recovery target')
        _restore_backup(backup, path)


def _replace_using_persistent_backup(path, compact):
    """A compressed durable copy lets a full volume recover without extra capacity."""
    backup = path.with_name(path.name + RECOVERY_SUFFIX)
    if backup.exists():
        raise OSError('Pending storage recovery must finish first')
    with tempfile.TemporaryDirectory(prefix='forex-compress-') as temporary:
        compressed = Path(temporary) / 'backup.gz'
        with compact.open('rb') as source, gzip.open(compressed, 'wb', compresslevel=6) as target:
            shutil.copyfileobj(source, target)
        if shutil.disk_usage(path.parent).free < compressed.stat().st_size + 1024 * 1024:
            _evict_regenerable_cache(path.parent)
            if shutil.disk_usage(path.parent).free < compressed.stat().st_size + 1024 * 1024:
                # A larger dictionary can exploit repeated historical candle
                # evidence across rows when gzip's 32 KiB window cannot.
                tighter=Path(temporary)/'backup.xz'
                with compact.open('rb') as source, lzma.open(tighter,'wb',preset=3) as target:
                    shutil.copyfileobj(source,target)
                if tighter.stat().st_size < compressed.stat().st_size:
                    compressed=tighter
            if shutil.disk_usage(path.parent).free < compressed.stat().st_size + 1024 * 1024:
                LOG.warning('STORAGE_BACKUP_ROOM | file=%s | backup_bytes=%s | free_bytes=%s',
                            path.name, compressed.stat().st_size, shutil.disk_usage(path.parent).free)
                return False
        pending = backup.with_name(backup.name + '.pending')
        try:
            fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with compressed.open('rb') as source, os.fdopen(fd, 'wb') as target:
                shutil.copyfileobj(source, target)
                target.flush()
                os.fsync(target.fileno())
            os.replace(pending, backup)
            _sync_directory(path.parent)
        finally:
            if pending.exists():
                pending.unlink()
    LOG.info('STORAGE_RECOVERY_BACKUP | file=%s | compact_bytes=%s | backup_bytes=%s',
             path.name, compact.stat().st_size, backup.stat().st_size)
    _restore_backup(backup, path)
    return True

def _connect(path):
    db = sqlite3.connect(path, timeout=5)
    db.execute('PRAGMA busy_timeout=5000')
    db.execute('PRAGMA temp_store=MEMORY')
    return db

def _tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}

def _delete(db, table, condition, parameters=()):
    """Small rollback journals also work when recovering a nearly full disk."""
    count = 0
    while True:
        cursor = db.execute(f'DELETE FROM "{table}" WHERE rowid IN '
                            f'(SELECT rowid FROM "{table}" WHERE {condition} LIMIT 25)', parameters)
        db.commit()
        count += cursor.rowcount
        if cursor.rowcount < 25:
            return count

def prune_database(path, now):
    removed = {}
    cutoff = (now - timedelta(days=5)).isoformat()
    with closing(_connect(path)) as db:
        tables = _tables(db)
        lane = path.name.startswith('entrylab_v1_') and path.name != 'entrylab_v1_observations.db'
        for table, (time_column, maximum) in DIAGNOSTICS.items():
            if table not in tables:
                continue
            columns = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
            if time_column not in columns:
                continue
            if lane and table in LANE_DUPLICATES:
                removed[table] = _delete(db, table, '1=1')
                continue
            removed[table] = _delete(db, table, f'"{time_column}" < ?', (cutoff,))
            boundary = db.execute(f'SELECT "{time_column}" FROM "{table}" '
                                  f'ORDER BY "{time_column}" DESC LIMIT 1 OFFSET ?', (maximum,)).fetchone()
            if boundary:
                removed[table] += _delete(db, table, f'"{time_column}" <= ?', boundary)
        if 'analyses' in tables:
            columns = {r[1] for r in db.execute('PRAGMA table_info(analyses)')}
            if {'id', 'created_at', 'decision', 'telegram_sent', 'telegram_attempted'} <= columns:
                condition = "decision IN ('WAIT','NO_TRADE') AND telegram_sent=0 AND telegram_attempted=0"
                for table in ('signal_snapshots', 'pending_signals', 'trade_ai_reviews'):
                    if table in tables:
                        condition += f' AND id NOT IN (SELECT analysis_id FROM "{table}" WHERE analysis_id IS NOT NULL)'
                boundary = db.execute(f'SELECT created_at FROM analyses WHERE {condition} '
                                      'ORDER BY created_at DESC LIMIT 1 OFFSET 2000').fetchone()
                threshold = max(cutoff, boundary[0]) if boundary else cutoff
                removed['analyses_wait_only'] = _delete(db, 'analyses', condition + ' AND created_at < ?', (threshold,))
        from .storage_codec import compact
        for table, column in (('analyses', 'payload'), ('trade_ai_reviews', 'payload'), ('no_signal_scan_diagnostics', 'payload'),
                              ('v3_market_group_scans', 'payload'), ('v3_agent_team_sessions', 'review_json')):
            if table not in tables:
                continue
            columns = {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}
            if column not in columns:
                continue
            ids = [r[0] for r in db.execute(f'SELECT rowid FROM "{table}" WHERE length("{column}")>=4096 '
                                           f'AND length("{column}")<=? AND instr("{column}",?)=0',
                                           (64*MIB, '"$storage"'))]
            saved = compressed = 0
            for row_id in ids:
                raw = db.execute(f'SELECT "{column}" FROM "{table}" WHERE rowid=?', (row_id,)).fetchone()[0]
                try:
                    packed = compact(raw)
                except (ValueError, TypeError):
                    continue
                if packed == raw:
                    continue
                db.execute(f'UPDATE "{table}" SET "{column}"=? WHERE rowid=?', (packed, row_id))
                compressed += 1
                saved += len(raw.encode('utf-8'))-len(packed.encode('utf-8'))
                if compressed % 25 == 0:
                    db.commit()
            db.commit()
            if compressed:
                LOG.info('STORAGE_JSON_COMPACT | file=%s | table=%s | rows=%s | saved_json_bytes=%s | lossless=true',
                         path.name, table, compressed, saved)
    return removed

def _evict_regenerable_cache(root):
    """Never reset Twelve Data/IG budgets or remove the canonical candle store."""
    path = root / 'yfinance_cache.sqlite3'
    if not path.is_file() or path.is_symlink():
        return 0
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if _tables(db) - {'yfinance_cache', 'sqlite_sequence'}:
            return 0
    freed = 0
    for candidate in (path, Path(str(path) + '-wal'), Path(str(path) + '-shm')):
        if candidate.is_file() and not candidate.is_symlink():
            freed += candidate.stat().st_size
            candidate.unlink()
    LOG.warning('STORAGE_CACHE_REBUILD | file=%s | bytes=%s | protected_history_removed=false', path.name, freed)
    return freed

def compact_database(path):
    """Startup-only verified copy/atomic replacement; keep source until complete."""
    with closing(_connect(path)) as db:
        try:
            layout=db.execute('SELECT name,SUM(pgsize) FROM dbstat GROUP BY name ORDER BY SUM(pgsize) DESC LIMIT 12').fetchall()
            LOG.info('STORAGE_TABLE_LAYOUT | file=%s | table_bytes=%s',path.name,json.dumps(layout))
        except sqlite3.Error:
            pass
        page_size = db.execute('PRAGMA page_size').fetchone()[0]
        pages = db.execute('PRAGMA page_count').fetchone()[0]
        free_pages = db.execute('PRAGMA freelist_count').fetchone()[0]
        LOG.info('STORAGE_DB_LAYOUT | file=%s | allocated_bytes=%s | free_page_bytes=%s | active_page_bytes=%s',
                 path.name, pages*page_size, free_pages*page_size, (pages-free_pages)*page_size)
        threshold = 256 * 1024 if shutil.disk_usage(path.parent).free < 64 * MIB else 4 * MIB
        if free_pages * page_size < threshold or (shutil.disk_usage(path.parent).free >= 64*MIB and free_pages < pages * .10):
            return 0
        # A WAL checkpoint must finish before replacing a SQLite database.
        checkpoint = db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if checkpoint and checkpoint[0] != 0:
            return 0
        estimated = (pages - free_pages) * page_size
        if shutil.disk_usage(tempfile.gettempdir()).free < estimated + 32 * MIB:
            return 0
        with tempfile.TemporaryDirectory(prefix='forex-storage-') as temporary:
            compact = Path(temporary) / 'compact.db'
            db.execute('VACUUM INTO ?', (str(compact),))
            with closing(sqlite3.connect(compact)) as verified:
                if verified.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise sqlite3.DatabaseError('Compacted database integrity check failed')
            size = compact.stat().st_size
            if shutil.disk_usage(path.parent).free < size + 8 * MIB:
                before = path.stat().st_size
                db.close()
                if _replace_using_persistent_backup(path, compact):
                    return max(0, before - path.stat().st_size)
                return 0
            destination = path.with_name(path.name + '.storage-next')
            try:
                with compact.open('rb') as source, destination.open('wb') as target:
                    shutil.copyfileobj(source, target)
                    target.flush()
                    os.fsync(target.fileno())
                before = path.stat().st_size
                db.close()
                os.replace(destination, path)
                _sync_directory(path.parent)
                for suffix in ('-wal', '-shm'):
                    sidecar = Path(str(path) + suffix)
                    if sidecar.exists():
                        sidecar.unlink()
                return max(0, before - size)
            finally:
                if destination.exists():
                    destination.unlink()

def maintain_storage(state_dir, *, startup=False, now=None, force=False):
    root = Path(state_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if startup:
        # Failure intentionally blocks startup: never admit new writes while
        # a sealed recovery backup still needs restoration.
        recover_pending(root)
    now = now or datetime.now(UTC)
    stamp = now.timestamp()
    if not startup and not force and stamp - _last_run.get(str(root), 0) < 1800:
        return
    _last_run[str(root)] = stamp
    paths = sorted({*root.glob('*.db'), *root.glob('*.sqlite3')}, key=lambda p: p.stat().st_size)
    paths = [p for p in paths if p.is_file() and not p.is_symlink()]
    inventory = sorted(((p.name, p.stat().st_size) for p in paths), key=lambda x: -x[1])
    LOG.info('STORAGE_INVENTORY | free_bytes=%s | files=%s', shutil.disk_usage(root).free, json.dumps(inventory))
    if startup and shutil.disk_usage(root).free < 32 * MIB:
        _evict_regenerable_cache(root)
    for path in paths:
        if not path.exists():
            continue
        try:
            removed = prune_database(path, now)
            reclaimed = compact_database(path) if startup else 0
            LOG.info('STORAGE_MAINTENANCE | file=%s | removed=%s | reclaimed_bytes=%s',
                     path.name, json.dumps(removed), reclaimed)
        except (sqlite3.Error, OSError) as exc:
            if path.with_name(path.name + RECOVERY_SUFFIX).exists():
                raise
            LOG.error('STORAGE_MAINTENANCE_FAILED | file=%s | error_type=%s | code=%s',
                      path.name, type(exc).__name__, getattr(exc, 'sqlite_errorname', getattr(exc, 'errno', 'UNKNOWN')))
    LOG.info('STORAGE_HEALTH | free_bytes=%s | protected_trade_history=true', shutil.disk_usage(root).free)
