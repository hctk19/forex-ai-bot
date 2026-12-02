"""Persistent, provider-coherent candle storage for IG commodities.

The canonical family is deliberately limited to IG_STREAM and IG_REST.  Data
from Yahoo or TwelveData may be stored for audit purposes, but is never read
as part of an IG canonical series.
"""

from __future__ import annotations

from math import isfinite
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterable, Iterator, Sequence

from .models import Candle, Timeframe


LOG = logging.getLogger("market_analyst.commodity_store")

IG_CANONICAL_SOURCES = ("IG_STREAM", "IG_REST")
KNOWN_CANDLE_SOURCES = frozenset((*IG_CANONICAL_SOURCES, "YFINANCE", "TWELVEDATA"))


@dataclass(frozen=True)
class PersistenceStatus:
    backend: str
    persistent: bool
    reason: str
    candle_count: int


class CommodityCandleStore:
    """Thread-safe PostgreSQL/Neon store with a controlled SQLite fallback."""

    def __init__(
        self, *, database_url: str | None = None,
        sqlite_path: str | Path | None = None,
    ) -> None:
        self.database_url = (
            os.getenv("DATABASE_URL", "").strip()
            if database_url is None else database_url.strip()
        )
        state_dir = Path(os.getenv("V2_STATE_DIR", "."))
        self.sqlite_path = Path(sqlite_path) if sqlite_path else state_dir / "commodity_candles.sqlite3"
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._backend: str | None = None
        self._fallback_reason = "DATABASE_URL_NOT_CONFIGURED"
        self.backend_preference=os.getenv('COMMODITY_STORE_BACKEND','auto').strip().lower()
        if self.backend_preference not in {'auto','sqlite','postgres'}:
            raise ValueError('COMMODITY_STORE_BACKEND must be auto, sqlite or postgres')

    @property
    def backend(self) -> str:
        self._ensure_initialized()
        return self._backend or "sqlite"

    def status(self) -> PersistenceStatus:
        self._ensure_initialized()
        sqlite_persistent = (
            self.backend == "sqlite"
            and os.getenv("V2_PERSISTENT_STORAGE", "false").lower() == "true"
            and self.sqlite_path.parent.resolve()
            == Path(os.getenv("V2_STATE_DIR", ".")).expanduser().resolve()
        )
        return PersistenceStatus(
            self.backend, self.backend == "postgres" or sqlite_persistent,
            "OK" if self.backend == "postgres" or sqlite_persistent else self._fallback_reason,
            self.count(),
        )

    def upsert(
        self, symbol: str, timeframe: Timeframe, candles: Iterable[Candle],
        *, source: str, completed: bool = True,
    ) -> int:
        if source not in KNOWN_CANDLE_SOURCES:
            raise ValueError(f"Unsupported commodity candle source: {source}")
        values = tuple(candles)
        if not values:
            return 0
        now = datetime.now(UTC)
        with self._lock, self._connection() as connection:
            for candle in values:
                self._execute(
                    connection,
                    """INSERT INTO commodity_candles
                    (symbol,timeframe,open_time_utc,\"open\",high,low,close,source,
                    completed,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(symbol,timeframe,open_time_utc,source) DO UPDATE SET
                    \"open\"=excluded.\"open\",high=excluded.high,low=excluded.low,
                    close=excluded.close,completed=excluded.completed,
                    updated_at=excluded.updated_at""",
                    (
                        symbol, timeframe.value, _timestamp_value(candle.timestamp, self.backend),
                        candle.open, candle.high, candle.low, candle.close, source,
                        bool(completed), _timestamp_value(now, self.backend),
                        _timestamp_value(now, self.backend),
                    ),
                )
            connection.commit()
        return len(values)

    def completed_candles(
        self, symbol: str, timeframe: Timeframe, limit: int,
        *, sources: Sequence[str] = IG_CANONICAL_SOURCES,
        symbol_aliases: Sequence[str] = (),
        timeframe_aliases: Sequence[str] = (),
    ) -> tuple[Candle, ...]:
        if limit <= 0:
            return ()
        selected_sources = tuple(item for item in sources if item in KNOWN_CANDLE_SOURCES)
        if not selected_sources:
            return ()
        symbols = tuple(dict.fromkeys(
            item.strip().upper() for item in (symbol, *symbol_aliases)
            if isinstance(item, str) and item.strip()
        ))
        timeframes = tuple(dict.fromkeys(
            item.strip().lower() for item in (timeframe.value, *timeframe_aliases)
            if isinstance(item, str) and item.strip()
        ))
        normalized_sources = tuple(dict.fromkeys(
            _normalized_source(item) for item in selected_sources
        ))
        symbol_marks = ",".join("?" for _ in symbols)
        timeframe_marks = ",".join("?" for _ in timeframes)
        source_marks = ",".join("?" for _ in normalized_sources)
        with self._lock, self._connection() as connection:
            rows = self._execute(
                connection,
                f"""SELECT open_time_utc,\"open\",high,low,close,source
                FROM commodity_candles
                WHERE UPPER(symbol) IN ({symbol_marks})
                AND LOWER(timeframe) IN ({timeframe_marks}) AND completed=?
                AND UPPER(REPLACE(source,'-','_')) IN ({source_marks})
                ORDER BY open_time_utc DESC LIMIT ?""",
                (
                    *symbols, *timeframes, True, *normalized_sources,
                    limit * max(1, len(symbols)) * max(1, len(timeframes))
                    * len(normalized_sources) * 2,
                ),
            ).fetchall()
        # IG_STREAM wins over IG_REST for the same timestamp, but both remain
        # one coherent IG price family.  Third-party rows are never selected.
        priority = {
            _normalized_source(source): len(selected_sources) - index
            for index, source in enumerate(selected_sources)
        }
        by_time: dict[datetime, tuple[int, Candle]] = {}
        for raw_time, open_, high, low, close, source in rows:
            timestamp = _as_utc(raw_time)
            candidate = Candle(timestamp, float(open_), float(high), float(low), float(close))
            score = priority.get(_normalized_source(str(source)), 0)
            if timestamp not in by_time or score > by_time[timestamp][0]:
                by_time[timestamp] = (score, candidate)
        return tuple(item[1] for item in sorted(by_time.values(), key=lambda value: value[1].timestamp)[-limit:])

    def count(
        self, symbol: str | None = None, timeframe: Timeframe | None = None,
        *, sources: Sequence[str] | None = None,
    ) -> int:
        clauses = ["completed=?"]
        params: list[object] = [True]
        if symbol is not None:
            clauses.append("symbol=?")
            params.append(symbol)
        if timeframe is not None:
            clauses.append("timeframe=?")
            params.append(timeframe.value)
        if sources:
            clauses.append("source IN (" + ",".join("?" for _ in sources) + ")")
            params.extend(sources)
        with self._lock, self._connection() as connection:
            row = self._execute(
                connection,
                "SELECT COUNT(DISTINCT open_time_utc) FROM commodity_candles WHERE " + " AND ".join(clauses),
                tuple(params),
            ).fetchone()
        return int(row[0]) if row else 0

    def latest(self, symbol: str, timeframe: Timeframe) -> Candle | None:
        values = self.completed_candles(symbol, timeframe, 1)
        return values[-1] if values else None

    def coverage(
        self, symbols: Sequence[str], timeframes: Sequence[Timeframe],
        *, sources: Sequence[str] = IG_CANONICAL_SOURCES,
    ) -> dict[tuple[str, Timeframe], int]:
        result = {(symbol, timeframe): 0 for symbol in symbols for timeframe in timeframes}
        if not symbols or not timeframes or not sources:
            return result
        symbol_marks = ",".join("?" for _ in symbols)
        timeframe_marks = ",".join("?" for _ in timeframes)
        source_marks = ",".join("?" for _ in sources)
        with self._lock, self._connection() as connection:
            rows = self._execute(
                connection,
                f"""SELECT symbol,timeframe,COUNT(DISTINCT open_time_utc)
                FROM commodity_candles WHERE completed=?
                AND symbol IN ({symbol_marks}) AND timeframe IN ({timeframe_marks})
                AND source IN ({source_marks}) GROUP BY symbol,timeframe""",
                (
                    True, *symbols, *(timeframe.value for timeframe in timeframes),
                    *sources,
                ),
            ).fetchall()
        timeframe_by_value = {timeframe.value: timeframe for timeframe in timeframes}
        for symbol, timeframe, count in rows:
            parsed = timeframe_by_value.get(str(timeframe))
            if parsed is not None:
                result[(str(symbol), parsed)] = int(count)
        return result

    def _ensure_initialized(self) -> None:
        if self._backend is not None:
            return
        with self._lock:
            if self._backend is not None:
                return
            persistent=os.getenv('V2_PERSISTENT_STORAGE','false').lower()=='true'
            pin_local=(self.backend_preference=='sqlite' or
                       self.backend_preference=='auto' and persistent and self._has_local_canonical_history())
            if pin_local:
                self._backend='sqlite'
                with closing(sqlite3.connect(self.sqlite_path,timeout=30)) as connection:
                    self._create_schema(connection,postgres=False)
                    connection.commit()
                # A recovered remote database must not hide the newer fallback
                # history. Import its recent real delta once, then keep reads
                # and writes on the same persistent local database.
                if self.database_url:self._import_remote_tail()
                LOG.info('COMMODITY_STORE_PINNED | backend=sqlite | persistent=%s | reason=EXISTING_LOCAL_HISTORY_OR_EXPLICIT_CONFIG',persistent)
                return
            if self.database_url:
                attempts = max(1, int(os.getenv("DATABASE_CONNECT_RETRIES", "3")))
                last_error: Exception | None = None
                for attempt in range(1, attempts + 1):
                    try:
                        with self._postgres_connection() as connection:
                            self._create_schema(connection, postgres=True)
                            connection.commit()
                        self._backend = "postgres"
                        if attempt > 1:
                            LOG.info(
                                "PERSISTENCE_POSTGRES_RECOVERED | attempt=%s/%s",
                                attempt, attempts,
                            )
                        return
                    except Exception as exc:
                        last_error = exc
                        if attempt < attempts:
                            LOG.warning(
                                "PERSISTENCE_POSTGRES_RETRY | attempt=%s/%s | error_type=%s",
                                attempt, attempts, type(exc).__name__,
                            )
                            time.sleep(min(1.0, 0.25 * attempt))
                self._fallback_reason = "POSTGRES_UNAVAILABLE"
                LOG.warning(
                    "PERSISTENCE_POSTGRES_UNAVAILABLE | attempts=%s | error_type=%s | "
                    "action=SQLITE_PERSISTENT_FALLBACK",
                    attempts, type(last_error).__name__ if last_error else "Unknown",
                )
            self._backend = "sqlite"
            with closing(sqlite3.connect(self.sqlite_path, timeout=30)) as connection:
                self._create_schema(connection, postgres=False)
                connection.commit()

    def restore_stream_window(self, symbol: str, start: datetime, end: datetime) -> int:
        """Fill missing local M5 stream rows from the shared collector archive."""
        if not self.database_url or self.backend != "sqlite":
            return 0
        try:
            with self._postgres_connection() as remote:
                rows = self._execute(remote, """
                    SELECT open_time_utc, "open", high, low, close
                    FROM commodity_candles
                    WHERE symbol=? AND timeframe=? AND source='IG_STREAM' AND completed=?
                      AND open_time_utc BETWEEN ? AND ?
                    ORDER BY open_time_utc
                """, (symbol, Timeframe.M5.value, True, start, end)).fetchall()
            now = datetime.now(UTC).isoformat()
            with self._lock, self._connection() as local:
                before = local.total_changes
                for stamp, opening, high, low, close_price in rows:
                    utc = _as_utc(stamp)
                    prices = (opening, high, low, close_price)
                    if (utc.second or utc.microsecond or utc.minute % 5
                            or utc + timedelta(minutes=5) > datetime.fromisoformat(now)
                            or not all(isinstance(v, (int, float)) and isfinite(v) for v in prices)
                            or not low <= min(opening, close_price) <= max(opening, close_price) <= high):
                        continue
                    local.execute("""
                        INSERT INTO commodity_candles
                        (symbol,timeframe,open_time_utc,"open",high,low,close,source,
                         completed,created_at,updated_at) VALUES (?,?,?,?,?,?,?,'IG_STREAM',1,?,?)
                        ON CONFLICT(symbol,timeframe,open_time_utc,source) DO NOTHING
                    """, (symbol, Timeframe.M5.value, utc.isoformat(), opening, high,
                          low, close_price, now, now))
                local.commit()
                return local.total_changes - before
        except Exception as exc:
            LOG.warning("IG_ARCHIVE_READ_UNAVAILABLE | symbol=%s | error_type=%s",
                        symbol, type(exc).__name__)
            return 0

    def _has_local_canonical_history(self):
        if not self.sqlite_path.is_file():return False
        try:
            with closing(sqlite3.connect(self.sqlite_path.resolve().as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
                if db.execute('PRAGMA quick_check').fetchone()[0]!='ok':return False
                return db.execute("SELECT 1 FROM commodity_candles WHERE completed=1 AND UPPER(REPLACE(source,'-','_')) IN ('IG_STREAM','IG_REST') LIMIT 1").fetchone() is not None
        except (sqlite3.Error,OSError):return False

    def _import_remote_tail(self):
        try:
            with self._postgres_connection() as remote:
                rows=self._execute(remote,
                    'SELECT symbol,timeframe,open_time_utc,"open",high,low,close,source,completed,created_at,updated_at FROM ('
                    'SELECT symbol,timeframe,open_time_utc,"open",high,low,close,source,completed,created_at,updated_at, '
                    'ROW_NUMBER() OVER(PARTITION BY symbol,timeframe,source ORDER BY open_time_utc DESC) AS tail_rank '
                    'FROM commodity_candles WHERE completed=?) tails WHERE tail_rank<=300 '
                    'ORDER BY updated_at DESC LIMIT 200000',(True,)).fetchall()
            values=[]
            for symbol,tf,stamp,open_,high,low,close,source,completed,created,updated in rows:
                if _normalized_source(str(source)) not in KNOWN_CANDLE_SOURCES:continue
                candle=Candle(_as_utc(stamp),float(open_),float(high),float(low),float(close))
                values.append((symbol,tf,candle.timestamp.isoformat(),candle.open,candle.high,candle.low,candle.close,
                               source,bool(completed),_as_utc(created).isoformat(),_as_utc(updated).isoformat()))
            with closing(sqlite3.connect(self.sqlite_path,timeout=30)) as local,local:
                if values:
                    backup=self.sqlite_path.with_name(self.sqlite_path.stem+'.before_backend_reconcile.sqlite3')
                    if not backup.exists():
                        pending=backup.with_name(backup.name+'.pending')
                        with closing(sqlite3.connect(pending)) as destination:
                            local.backup(destination)
                            if destination.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                                raise RuntimeError('CANONICAL_BACKUP_INTEGRITY_FAILED')
                        os.replace(pending,backup)
                before=local.total_changes
                local.executemany('''INSERT INTO commodity_candles
                    (symbol,timeframe,open_time_utc,"open",high,low,close,source,completed,created_at,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(symbol,timeframe,open_time_utc,source) DO UPDATE SET
                    "open"=excluded."open",high=excluded.high,low=excluded.low,close=excluded.close,
                    completed=excluded.completed,updated_at=excluded.updated_at
                    WHERE julianday(excluded.updated_at)>julianday(commodity_candles.updated_at)''',values)
                changed=local.total_changes-before
            LOG.info('COMMODITY_REMOTE_TAIL_IMPORTED | selected=%s | changed=%s | remote_modified=false',len(rows),changed)
        except Exception as exc:
            # Preserve the existing local transaction and all remote rows on
            # failure. Only exception type is safe; connection errors hold URLs.
            LOG.warning('COMMODITY_REMOTE_TAIL_UNAVAILABLE | error_type=%s | action=KEEP_PERSISTENT_LOCAL_HISTORY',type(exc).__name__)

    @contextmanager
    def _connection(self) -> Iterator[object]:
        self._ensure_initialized()
        if self._backend == "postgres":
            with self._postgres_connection() as connection:
                yield connection
            return
        with closing(sqlite3.connect(self.sqlite_path, timeout=30)) as connection:
            yield connection

    @contextmanager
    def _postgres_connection(self) -> Iterator[object]:
        import psycopg

        timeout = max(1, int(os.getenv("DATABASE_CONNECT_TIMEOUT_SEC", "5")))
        connection = psycopg.connect(self.database_url, connect_timeout=timeout)
        try:
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _execute(connection, sql: str, params: Sequence[object] = ()):
        module = type(connection).__module__.split(".", 1)[0]
        statement = sql.replace("?", "%s") if module == "psycopg" else sql
        return connection.execute(statement, params)

    @staticmethod
    def _create_schema(connection, *, postgres: bool) -> None:
        timestamp_type = "TIMESTAMPTZ" if postgres else "TEXT"
        boolean_type = "BOOLEAN" if postgres else "INTEGER"
        statement = f"""CREATE TABLE IF NOT EXISTS commodity_candles (
            symbol TEXT NOT NULL,
            timeframe TEXT NOT NULL,
            open_time_utc {timestamp_type} NOT NULL,
            \"open\" DOUBLE PRECISION NOT NULL,
            high DOUBLE PRECISION NOT NULL,
            low DOUBLE PRECISION NOT NULL,
            close DOUBLE PRECISION NOT NULL,
            source TEXT NOT NULL,
            completed {boolean_type} NOT NULL,
            created_at {timestamp_type} NOT NULL,
            updated_at {timestamp_type} NOT NULL,
            PRIMARY KEY(symbol,timeframe,open_time_utc,source)
        )"""
        connection.execute(statement)
        connection.execute(
            "CREATE INDEX IF NOT EXISTS commodity_candles_symbol_tf_time "
            "ON commodity_candles(symbol,timeframe,open_time_utc DESC)"
        )


def aggregate_complete_candles(
    candles: Sequence[Candle], source_timeframe: Timeframe,
    target_timeframe: Timeframe, *, now: datetime | None = None,
) -> tuple[Candle, ...]:
    """Aggregate only full, contiguous and already-completed source buckets."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    if source_timeframe == Timeframe.M5 and target_timeframe in {
        Timeframe.M15, Timeframe.H1, Timeframe.H4,
    }:
        factor = {
            Timeframe.M15: 3, Timeframe.H1: 12, Timeframe.H4: 48,
        }[target_timeframe]
        source_seconds = 300
        target_seconds = source_seconds * factor
        return _aggregate_fixed(candles, factor, source_seconds, target_seconds, now)
    if source_timeframe == Timeframe.M15 and target_timeframe == Timeframe.H1:
        return _aggregate_fixed(candles, 4, 900, 3600, now)
    if source_timeframe == Timeframe.H1 and target_timeframe == Timeframe.H4:
        return _aggregate_fixed(candles, 4, 3600, 14400, now)
    if source_timeframe == Timeframe.DAILY and target_timeframe == Timeframe.WEEKLY:
        return _aggregate_week(candles, now)
    raise ValueError(f"Unsupported canonical aggregation: {source_timeframe.value}->{target_timeframe.value}")


def _aggregate_fixed(
    candles: Sequence[Candle], factor: int, source_seconds: int,
    target_seconds: int, now: datetime,
) -> tuple[Candle, ...]:
    buckets: dict[datetime, list[Candle]] = {}
    for candle in candles:
        timestamp = candle.timestamp.astimezone(UTC)
        epoch = int(timestamp.timestamp())
        boundary = datetime.fromtimestamp(epoch - epoch % target_seconds, tz=UTC)
        buckets.setdefault(boundary, []).append(candle)
    result = []
    for boundary, group in sorted(buckets.items()):
        ordered = sorted({item.timestamp: item for item in group}.values(), key=lambda item: item.timestamp)
        expected = [boundary + timedelta(seconds=source_seconds * index) for index in range(factor)]
        actual = [item.timestamp.astimezone(UTC) for item in ordered]
        if actual != expected or boundary + timedelta(seconds=target_seconds) > now:
            continue
        result.append(_combine(boundary, ordered))
    return tuple(result)


def _aggregate_week(candles: Sequence[Candle], now: datetime) -> tuple[Candle, ...]:
    buckets: dict[datetime, list[Candle]] = {}
    current_week = (now - timedelta(days=now.weekday())).date()
    for candle in candles:
        timestamp = candle.timestamp.astimezone(UTC)
        week = (timestamp - timedelta(days=timestamp.weekday())).date()
        if week >= current_week or timestamp.weekday() >= 5:
            continue
        boundary = datetime.combine(week, datetime.min.time(), tzinfo=UTC)
        buckets.setdefault(boundary, []).append(candle)
    result = []
    for boundary, group in sorted(buckets.items()):
        ordered = sorted({item.timestamp.date(): item for item in group}.values(), key=lambda item: item.timestamp)
        if len(ordered) != 5:
            continue
        result.append(_combine(boundary, ordered))
    return tuple(result)


def _combine(boundary: datetime, candles: Sequence[Candle]) -> Candle:
    ordered = sorted(candles, key=lambda item: item.timestamp)
    return Candle(
        boundary, ordered[0].open, max(item.high for item in ordered),
        min(item.low for item in ordered), ordered[-1].close,
        sum(item.volume or 0 for item in ordered),
    )


def _timestamp_value(value: datetime, backend: str) -> object:
    normalized = value.astimezone(UTC)
    return normalized if backend == "postgres" else normalized.isoformat()


def _as_utc(value: object) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _normalized_source(value: str) -> str:
    """Normalize persisted spelling without widening the approved source family."""
    return value.strip().upper().replace("-", "_")

