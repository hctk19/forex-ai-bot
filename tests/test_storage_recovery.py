from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from market_analyst.storage_maintenance import (
    _evict_regenerable_cache, compact_database, prune_database, recover_pending, RECOVERY_SUFFIX,
)

NOW = datetime(2026, 11, 28, 10, tzinfo=UTC)


def test_wait_retention_preserves_trade_signal_links_and_sent_records(tmp_path):
    path = tmp_path / 'market_analyst.db'
    old = (NOW-timedelta(days=8)).isoformat()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE analyses(id TEXT,created_at TEXT,decision TEXT,telegram_sent INTEGER,telegram_attempted INTEGER,payload TEXT)')
        db.execute('CREATE TABLE pending_signals(analysis_id TEXT)')
        db.execute('CREATE TABLE trade_ai_reviews(analysis_id TEXT)')
        for key, side, sent in [('wait','WAIT',0),('buy','BUY',0),('sell','SELL',0),('sent','WAIT',1),('pending','WAIT',0),('review','WAIT',0)]:
            db.execute('INSERT INTO analyses VALUES(?,?,?,?,?,?)',(key,old,side,sent,0,'evidence'))
        db.execute("INSERT INTO pending_signals VALUES('pending')")
        db.execute("INSERT INTO trade_ai_reviews VALUES('review')")
    prune_database(path,NOW)
    with closing(sqlite3.connect(path)) as db:
        assert {r[0] for r in db.execute('SELECT id FROM analyses')} == {'buy','sell','sent','pending','review'}


def bloated_database(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE v3_paper_trades(id INTEGER PRIMARY KEY,status TEXT,review_json TEXT)')
        db.execute("INSERT INTO v3_paper_trades VALUES(1,'OPEN','original trade evidence')")
        db.execute('CREATE TABLE v3_research_meetings(at TEXT,payload TEXT)')
        db.executemany('INSERT INTO v3_research_meetings VALUES(?,?)',[(NOW.isoformat(),'x'*32768)]*300)


def test_startup_compaction_reclaims_lane_diagnostics_and_preserves_open_trade(tmp_path):
    path=tmp_path/'entrylab_v1_baseline.db'
    bloated_database(path)
    before=path.stat().st_size
    removed=prune_database(path,NOW)
    assert removed['v3_research_meetings']==300
    assert compact_database(path)>8*1024*1024
    assert path.stat().st_size<before/10
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT * FROM v3_paper_trades').fetchall()==[(1,'OPEN','original trade evidence')]
        assert db.execute('PRAGMA quick_check').fetchone()==('ok',)


def test_failed_compact_copy_keeps_original_database(tmp_path):
    path=tmp_path/'entrylab_v1_baseline.db';bloated_database(path);prune_database(path,NOW)
    original=path.read_bytes()
    with patch('market_analyst.storage_maintenance.shutil.copyfileobj',side_effect=OSError('simulated disk full')):
        with pytest.raises(OSError):compact_database(path)
    assert path.read_bytes()==original
    assert not path.with_name(path.name+'.storage-next').exists()


def low_space(root):
    import shutil
    actual=shutil.disk_usage
    return lambda p: SimpleNamespace(free=2*1024*1024) if Path(p)==root else actual(p)


def test_compressed_persistent_backup_recovers_when_second_copy_cannot_fit(tmp_path):
    path=tmp_path/'entrylab_v1_baseline.db';bloated_database(path);prune_database(path,NOW)
    with patch('market_analyst.storage_maintenance.shutil.disk_usage',side_effect=low_space(tmp_path)):
        assert compact_database(path)>8*1024*1024
    assert not path.with_name(path.name+RECOVERY_SUFFIX).exists()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT * FROM v3_paper_trades').fetchall()==[(1,'OPEN','original trade evidence')]


def test_interrupted_replacement_restores_from_sealed_backup_on_next_start(tmp_path):
    import shutil
    path=tmp_path/'entrylab_v1_baseline.db';bloated_database(path);prune_database(path,NOW)
    actual=shutil.copyfileobj
    def interrupted(source,target,*args,**kwargs):
        if str(getattr(target,'name','')).endswith('.storage-next'):
            target.write(b'partial restore')
            raise OSError('simulated process interruption after original removal')
        return actual(source,target,*args,**kwargs)
    with patch('market_analyst.storage_maintenance.shutil.disk_usage',side_effect=low_space(tmp_path)),patch('market_analyst.storage_maintenance.shutil.copyfileobj',side_effect=interrupted):
        with pytest.raises(OSError):compact_database(path)
    assert not path.exists()
    assert path.with_name(path.name+RECOVERY_SUFFIX).exists()
    recover_pending(tmp_path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT * FROM v3_paper_trades').fetchall()==[(1,'OPEN','original trade evidence')]
        assert db.execute('PRAGMA quick_check').fetchone()==('ok',)
    assert not path.with_name(path.name+RECOVERY_SUFFIX).exists()


def test_corrupt_recovery_backup_never_removes_existing_database(tmp_path):
    path=tmp_path/'main.db';bloated_database(path)
    original=path.read_bytes()
    path.with_name(path.name+RECOVERY_SUFFIX).write_bytes(b'not a valid gzip backup')
    with pytest.raises(OSError):recover_pending(tmp_path)
    assert path.read_bytes()==original


def test_emergency_eviction_refuses_any_database_with_budget_or_trade_tables(tmp_path):
    path=tmp_path/'yfinance_cache.sqlite3'
    with closing(sqlite3.connect(path)) as db,db:
        db.execute('CREATE TABLE yfinance_cache(payload TEXT)')
        db.execute('CREATE TABLE request_budget(used INTEGER)')
        db.execute('INSERT INTO request_budget VALUES(700)')
    assert _evict_regenerable_cache(tmp_path)==0
    with closing(sqlite3.connect(path)) as db:assert db.execute('SELECT used FROM request_budget').fetchone()==(700,)


def test_emergency_eviction_only_removes_reproducible_yahoo_cache(tmp_path):
    path=tmp_path/'yfinance_cache.sqlite3'
    with closing(sqlite3.connect(path)) as db,db:db.execute('CREATE TABLE yfinance_cache(payload TEXT)')
    protected=tmp_path/'twelvedata_cache.sqlite3';protected.write_bytes(b'quota accounting')
    assert _evict_regenerable_cache(tmp_path)>0
    assert not path.exists()
    assert protected.read_bytes()==b'quota accounting'


def test_experiment_review_does_not_duplicate_main_agent_research(tmp_path):
    from market_analyst.entry_lab import ExperimentJournal
    journal=ExperimentJournal(tmp_path/'main.db','baseline')
    with patch('market_analyst.agent_research.record',side_effect=AssertionError('duplicate research')):
        journal.record_review(dict(symbol='EUR/USD',decision='WAIT',blockers=['WAIT']),NOW)
    with closing(sqlite3.connect(journal.path)) as db:
        assert db.execute('SELECT COUNT(*) FROM v3_paper_reviews').fetchone()==(1,)
        assert db.execute('SELECT COUNT(*) FROM v3_paper_trades').fetchone()==(0,)


def test_optional_news_cache_full_does_not_crash_or_invent_verified_news(tmp_path):
    from market_analyst.specialty_feeds import Feed, collect
    unavailable=dict(validated_at=None,retry_at=None,items=[],status='UNAVAILABLE',available=False)
    with patch('market_analyst.specialty_feeds.sqlite3.connect',side_effect=sqlite3.OperationalError('database or disk is full')),patch('market_analyst.specialty_feeds._fetch',return_value=unavailable):
        batch=collect(NOW,tmp_path/'main.db',feeds=(Feed('Test','https://example.org/rss'),))
    assert batch.articles==()
    assert not next(iter(batch.health.values()))['available']


def test_failed_scan_is_not_logged_as_success(caplog):
    from market_analyst import app
    caplog.set_level('INFO',logger='market_analyst')
    with patch.object(app,'_scan_once_impl',side_effect=sqlite3.OperationalError('database or disk is full')):
        with pytest.raises(sqlite3.OperationalError):app.scan_once()
    messages=[r.getMessage() for r in caplog.records]
    assert not any(m.startswith('SCAN_COMPLETE') for m in messages)
    assert any(m.startswith('SCAN_FAILED') for m in messages)
    assert not app._SCAN_SINGLE_FLIGHT.locked()


def test_tight_backup_fallback_is_detected_and_restored_after_interruption(tmp_path):
    import lzma
    import gzip
    import shutil
    path=tmp_path/'main.db'
    with closing(sqlite3.connect(path)) as db,db:
        db.execute('CREATE TABLE history(payload BLOB)')
        import random
        block=random.Random(42).randbytes(100000)
        db.executemany('INSERT INTO history VALUES(?)',[(block,)]*20)
    original=path.read_bytes()
    actual=shutil.disk_usage
    def space(p):
        return SimpleNamespace(free=1500000) if Path(p)==tmp_path else actual(p)
    from market_analyst.storage_maintenance import _replace_using_persistent_backup
    with patch('market_analyst.storage_maintenance.shutil.disk_usage',side_effect=space),patch('market_analyst.storage_maintenance._restore_backup',side_effect=OSError('interrupted')):
        with pytest.raises(OSError):_replace_using_persistent_backup(path,path)
    backup=path.with_name(path.name+RECOVERY_SUFFIX)
    assert backup.read_bytes().startswith(b'\xfd7zXZ\x00')
    assert lzma.decompress(backup.read_bytes())==original
    recover_pending(tmp_path)
    assert path.read_bytes()==original
    assert not backup.exists()
