"""Persistent, closed-candle Yahoo Finance provider for forex and indices."""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Mapping, Sequence

from .decision import ExecutionQuality
from .market_data import MarketDataUnavailable, normalize_candles
from .models import Candle, Timeframe


LOG = logging.getLogger("market_analyst.yfinance")


@dataclass(frozen=True)
class YFinanceSanitizeStats:
    symbol: str
    timeframe: Timeframe
    raw_rows: int
    market_missing_rows: int
    repaired: int
    invalid_dropped: int
    valid_before_tail: int
    valid_rows: int

    @property
    def dropped(self) -> int:
        """Backward-compatible corruption count; market closures are separate."""
        return self.invalid_dropped


REQUIRED_HISTORY: Mapping[Timeframe, int] = {
    Timeframe.WEEKLY: 260,
    Timeframe.DAILY: 320,
    Timeframe.H4: 320,
    Timeframe.H1: 400,
    Timeframe.M15: 400,
    Timeframe.M5: 400,
}
# Session-bound indices can yield fewer UTC-aligned H4 buckets than 24/7
# instruments. Two thousand valid H1 rows preserve a generous H4/EMA warmup
# without carrying the former 17k+ hourly histories through the runtime.
H1_FOR_H4_HISTORY = 2_000


YFINANCE_SYMBOLS: Mapping[str, str] = {
    "EUR/USD": "EURUSD=X", "GBP/USD": "GBPUSD=X", "USD/JPY": "JPY=X",
    "USD/CHF": "CHF=X", "USD/CAD": "CAD=X", "AUD/USD": "AUDUSD=X",
    "NZD/USD": "NZDUSD=X", "EUR/JPY": "EURJPY=X", "GBP/JPY": "GBPJPY=X",
    "AUD/JPY": "AUDJPY=X", "NZD/JPY": "NZDJPY=X", "CAD/JPY": "CADJPY=X",
    "CHF/JPY": "CHFJPY=X", "EUR/GBP": "EURGBP=X", "EUR/AUD": "EURAUD=X",
    "EUR/CAD": "EURCAD=X", "EUR/CHF": "EURCHF=X", "EUR/NZD": "EURNZD=X",
    "GBP/AUD": "GBPAUD=X", "GBP/CAD": "GBPCAD=X", "GBP/CHF": "GBPCHF=X",
    "GBP/NZD": "GBPNZD=X", "AUD/CAD": "AUDCAD=X", "AUD/CHF": "AUDCHF=X",
    "AUD/NZD": "AUDNZD=X", "NZD/CAD": "NZDCAD=X", "NZD/CHF": "NZDCHF=X",
    "CAD/CHF": "CADCHF=X",
    "GER40": "^GDAXI", "US30": "^DJI", "NAS100": "^NDX", "SPX500": "^GSPC",
    "UK100": "^FTSE", "JPN225": "^N225",
    "FRA40": "^FCHI", "EU50": "^STOXX50E", "AUS200": "^AXJO", "HK50": "^HSI",
    "USD/NOK": "NOK=X", "USD/SEK": "SEK=X", "EUR/SEK": "EURSEK=X",
    "BTC/USD": "BTC-USD", "ETH/USD": "ETH-USD",
    "DXY": "DX-Y.NYB", "US10Y": "^TNX", "VIX": "^VIX",
}

# Explicit final fallbacks for the five IG commodity routes.  These are
# exchange-traded futures proxies and must never be presented as IG spot/CFD
# pricing.
YFINANCE_COMMODITY_PROXIES: Mapping[str, str] = {
    "XAU/USD": "GC=F", "XAG/USD": "SI=F", "WTI": "CL=F",
    "BRENT": "BZ=F", "NATGAS": "NG=F",
}


class YFinanceProvider:
    """Implements the V2 provider contract without consuming TwelveData budget."""

    INTERVALS = {
        Timeframe.WEEKLY: ("1wk", "6y"), Timeframe.DAILY: ("1d", "18mo"),
        Timeframe.H1: ("1h", "90d"), Timeframe.M15: ("15m", "10d"),
        Timeframe.M5: ("5m", "5d"),
    }
    SECONDS = {
        Timeframe.WEEKLY: 604800, Timeframe.DAILY: 86400, Timeframe.H4: 14400,
        Timeframe.H1: 3600, Timeframe.M15: 900, Timeframe.M5: 300,
    }

    def __init__(self, *, cache_path: str | Path | None = None) -> None:
        state_dir = Path(os.getenv("V2_STATE_DIR", "."))
        self.cache_path = Path(cache_path) if cache_path else state_dir / "yfinance_cache.sqlite3"
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._metrics = _empty_metrics()
        self._sanitize_stats: dict[tuple[str, Timeframe], YFinanceSanitizeStats] = {}
        self._last_batch_failures: dict[str, str] = {}
        self._initialize()

    def get_completed_candles(
        self, symbol: str, timeframe: Timeframe, limit: int, *, minimum_refresh_seconds: int | None = None,
    ) -> Sequence[Candle]:
        minimum_valid = _minimum_valid(limit)
        cached = self.cached_candles(symbol, timeframe, limit, allow_stale=False, minimum_refresh_seconds=minimum_refresh_seconds)
        if cached is not None and len(cached) >= minimum_valid:
            return cached
        if timeframe == Timeframe.H4:
            source_limit = max(H1_FOR_H4_HISTORY, limit) if limit >= 200 else max(limit * 4 + 8, limit)
            hourly = self.get_completed_candles(symbol, Timeframe.H1, source_limit, minimum_refresh_seconds=minimum_refresh_seconds)
            self._write_cache(symbol, Timeframe.H1, REQUIRED_HISTORY[Timeframe.H1], tuple(hourly[-REQUIRED_HISTORY[Timeframe.H1]:]))
            if limit != REQUIRED_HISTORY[Timeframe.H1]:
                self._write_cache(symbol, Timeframe.H1, limit, tuple(hourly[-limit:]))
            candles = _aggregate(hourly, timeframe, 4)[-limit:]
        else:
            ticker = self.yahoo_symbol(symbol)
            interval, _ = self.INTERVALS[timeframe]
            period = self._history_period(symbol, timeframe, limit)
            self._metrics["downloads"] += 1
            try:
                frame = self._download(ticker, interval, period)
            except Exception as exc:
                stale = self.cached_candles(symbol, timeframe, limit, allow_stale=True)
                if stale is not None and len(stale) >= minimum_valid:
                    LOG.info(
                        "Yahoo request unavailable; stale cache retained symbol=%s timeframe=%s error=%s",
                        symbol, timeframe.value, exc,
                    )
                    return stale
                raise MarketDataUnavailable(
                    f"Yahoo Finance request failed for {symbol} {timeframe.value}: {exc}"
                ) from None
            candles = self._normalize_frame(symbol, timeframe, frame, required_rows=limit)[-limit:]
        if len(candles) < minimum_valid:
            raise MarketDataUnavailable(f"{symbol} {timeframe.value} has no completed Yahoo Finance candles.")
        self._write_cache(symbol, timeframe, limit, tuple(candles))
        return tuple(candles)

    def prepare_scan(self, refresh_policies: Mapping[str, Mapping[Timeframe, int]], *, limit: int | None = None) -> None:
        """Refresh due Yahoo symbols in bounded multi-ticker downloads before analysis."""
        started = time.monotonic()
        batch_size = max(1, int(os.getenv("YFINANCE_BATCH_SIZE", "8")))
        max_workers = max(1, int(os.getenv("YFINANCE_MAX_WORKERS", "3")))
        self._metrics["batch_size"] = batch_size
        self._metrics["max_workers"] = max_workers
        for timeframe in (Timeframe.WEEKLY, Timeframe.DAILY, Timeframe.H1, Timeframe.M15, Timeframe.M5):
            stage_started = time.monotonic()
            due_by_period: dict[str, list[str]] = {}
            target_limit = (limit or REQUIRED_HISTORY[timeframe])
            cache_limit = max(H1_FOR_H4_HISTORY, REQUIRED_HISTORY[Timeframe.H1]) if timeframe == Timeframe.H1 and limit is None else target_limit
            for symbol, policy in refresh_policies.items():
                if self.cached_candles(
                    symbol, timeframe, cache_limit, allow_stale=False,
                    minimum_refresh_seconds=policy.get(timeframe),
                ) is None:
                    period = self._history_period(symbol, timeframe, target_limit)
                    due_by_period.setdefault(period, []).append(symbol)
            for period, due in due_by_period.items():
                for offset in range(0, len(due), batch_size):
                    self._refresh_batch(due[offset:offset + batch_size], timeframe, target_limit, period=period)
            stage_name = {
                Timeframe.WEEKLY: "yfinance_weekly", Timeframe.DAILY: "yfinance_daily",
                Timeframe.H1: "yfinance_h1", Timeframe.M15: "yfinance_m15", Timeframe.M5: "yfinance_m5",
            }[timeframe]
            seconds = round(time.monotonic() - stage_started, 4)
            self._metrics[f"{stage_name}_seconds"] = seconds
            LOG.info("SCAN_STAGE | stage=%s | seconds=%.4f", stage_name, seconds)
        self._metrics["cold_start_seconds"] = round(time.monotonic() - started, 4)

    def prepare_macro_scan(self, symbols: Sequence[str]) -> None:
        refresh_seconds = int(os.getenv("YFINANCE_MACRO_CACHE_SEC", "7200"))
        due = [
            symbol for symbol in symbols
            if self.cached_candles(
                symbol, Timeframe.DAILY, 2, allow_stale=False,
                minimum_refresh_seconds=refresh_seconds,
            ) is None
        ]
        if due:
            self._refresh_batch(due, Timeframe.DAILY, 2, period="5d")

    def _refresh_batch(
        self, symbols: Sequence[str], timeframe: Timeframe, limit: int, *, period: str | None = None,
    ) -> None:
        if not symbols:
            return
        tickers = tuple(self.yahoo_symbol(symbol) for symbol in symbols)
        interval, default_period = self.INTERVALS[timeframe]
        period = period or self._history_period(symbols[0], timeframe, limit) or default_period
        try:
            self._metrics["downloads"] += 1
            self._metrics["batches"] += 1
            self._metrics["max_batch_tickers"] = max(self._metrics["max_batch_tickers"], len(tickers))
            self._last_batch_failures = {}
            frame = self._download_batch(tickers, interval, period)
        except Exception as exc:
            LOG.warning("Yahoo batch unavailable interval=%s assets=%s error=%s", interval, len(symbols), exc)
            return
        for symbol, ticker in zip(symbols, tickers):
            try:
                self._store_downloaded_frame(
                    symbol, ticker, timeframe, limit, frame, ticker_count=len(tickers),
                )
            except Exception as exc:
                transient = self._last_batch_failures.get(ticker.upper())
                if transient and _is_transient_yahoo_error(transient):
                    self._retry_failed_symbol(
                        symbol, ticker, timeframe, limit, period, transient,
                    )
                else:
                    LOG.warning("Yahoo batch asset unavailable symbol=%s interval=%s error=%s", symbol, interval, exc)

    def _store_downloaded_frame(
        self, symbol: str, ticker: str, timeframe: Timeframe, limit: int,
        frame, *, ticker_count: int,
    ) -> None:
        selected = _select_ticker_frame(frame, ticker, ticker_count)
        source_limit = (
            max(H1_FOR_H4_HISTORY, REQUIRED_HISTORY[Timeframe.H1])
            if timeframe == Timeframe.H1 and limit >= REQUIRED_HISTORY[Timeframe.H1]
            else limit
        )
        candles = self._normalize_frame(symbol, timeframe, selected, required_rows=source_limit)
        minimum_valid = _minimum_valid(source_limit)
        if len(candles) < minimum_valid:
            raise MarketDataUnavailable(
                f"Yahoo sanitized history insufficient symbol={symbol} "
                f"timeframe={timeframe.value} valid={len(candles)} required={minimum_valid}"
            )
        if timeframe == Timeframe.H1:
            hourly = tuple(candles[-source_limit:])
            self._write_cache(symbol, Timeframe.H1, source_limit, hourly)
            h1_limit = limit if limit < REQUIRED_HISTORY[Timeframe.H1] else REQUIRED_HISTORY[Timeframe.H1]
            self._write_cache(symbol, Timeframe.H1, h1_limit, tuple(hourly[-h1_limit:]))
            h4_limit = limit if limit < REQUIRED_HISTORY[Timeframe.H4] else REQUIRED_HISTORY[Timeframe.H4]
            h4 = _aggregate(hourly, Timeframe.H4, 4)[-h4_limit:]
            if len(h4) >= _minimum_valid(h4_limit):
                self._write_cache(symbol, Timeframe.H4, h4_limit, tuple(h4))
        else:
            self._write_cache(symbol, timeframe, limit, tuple(candles[-limit:]))

    def _retry_failed_symbol(
        self, symbol: str, ticker: str, timeframe: Timeframe, limit: int,
        period: str, reason: str,
    ) -> bool:
        retries = max(0, int(os.getenv("YFINANCE_MAX_RETRIES", "1")))
        backoff = max(0.0, float(os.getenv("YFINANCE_RETRY_BACKOFF_SEC", "3")))
        interval = self.INTERVALS[timeframe][0]
        for retry in range(1, retries + 1):
            wait = backoff * (2 ** (retry - 1))
            LOG.info(
                "YF_RATE_LIMIT | symbol=%s | timeframe=%s | retry=%s | wait_seconds=%.2f",
                symbol, timeframe.value, retry, wait,
            )
            if wait:
                time.sleep(wait)
            try:
                self._metrics["downloads"] += 1
                frame = self._download(ticker, interval, period)
                self._store_downloaded_frame(
                    symbol, ticker, timeframe, limit, frame, ticker_count=1,
                )
                return True
            except Exception as exc:
                reason = str(exc)
                if not _is_transient_yahoo_error(exc):
                    break
        source_limit = (
            H1_FOR_H4_HISTORY
            if timeframe == Timeframe.H1 and limit >= REQUIRED_HISTORY[Timeframe.H1]
            else limit
        )
        cached = self.cached_candles(symbol, timeframe, source_limit, allow_stale=False)
        if cached is not None and len(cached) >= _minimum_valid(source_limit):
            LOG.info("YF_CACHE_FALLBACK | symbol=%s | timeframe=%s", symbol, timeframe.value)
            return True
        LOG.warning(
            "YF_UNAVAILABLE | symbol=%s | timeframe=%s | reason=RATE_LIMITED",
            symbol, timeframe.value,
        )
        return False

    def yahoo_symbol(self, symbol: str) -> str:
        try:
            return YFINANCE_SYMBOLS.get(symbol) or YFINANCE_COMMODITY_PROXIES[symbol]
        except KeyError as exc:
            raise MarketDataUnavailable(f"No Yahoo Finance catalogue mapping for {symbol}.") from exc

    def _history_period(self, symbol: str, timeframe: Timeframe, limit: int) -> str:
        """Return the smallest safe network window for this market session."""
        if timeframe == Timeframe.DAILY and limit <= 2:
            return "5d"
        ticker = self.yahoo_symbol(symbol)
        is_session_index = ticker.startswith("^")
        if timeframe == Timeframe.H1 and is_session_index:
            return "15mo"
        if timeframe in {Timeframe.M15, Timeframe.M5} and is_session_index:
            return "1mo"
        return self.INTERVALS[timeframe][1]

    def _download(self, ticker: str, interval: str, period: str):
        import yfinance as yf
        timeout = max(1.0, float(os.getenv("YFINANCE_HTTP_TIMEOUT_SEC", "20")))
        return yf.download(
            ticker, interval=interval, period=period, progress=False,
            auto_adjust=False, threads=False, timeout=timeout,
        )

    def _download_batch(self, tickers: Sequence[str], interval: str, period: str):
        import yfinance as yf
        workers = min(len(tickers), max(1, int(os.getenv("YFINANCE_MAX_WORKERS", "3"))))
        timeout = max(1.0, float(os.getenv("YFINANCE_HTTP_TIMEOUT_SEC", "20")))
        frame = yf.download(
            list(tickers), interval=interval, period=period, progress=False,
            auto_adjust=False, threads=workers, group_by="column", timeout=timeout,
        )
        self._last_batch_failures = _yfinance_transient_failures(tickers)
        return frame

    def _normalize_frame(
        self, symbol: str, timeframe: Timeframe, frame, *, required_rows: int | None = None,
    ) -> tuple[Candle, ...]:
        if frame is None or getattr(frame, "empty", True):
            raise MarketDataUnavailable(f"Yahoo Finance returned no data for {symbol} {timeframe.value}.")
        if hasattr(frame.columns, "levels"):
            frame.columns = frame.columns.get_level_values(0)
        raw_rows = len(frame.index)
        ohlc_columns = tuple(column for column in ("Open", "High", "Low", "Close") if column in frame.columns)
        if len(ohlc_columns) != 4:
            raise MarketDataUnavailable(f"Yahoo Finance response omitted OHLC columns for {symbol} {timeframe.value}.")
        market_missing_mask = frame.loc[:, ohlc_columns].isna().all(axis=1)
        market_missing = int(market_missing_mask.sum())
        frame = frame.loc[~market_missing_mask].sort_index(kind="stable")
        duplicate_rows = int(frame.index.duplicated(keep="last").sum())
        frame = frame.loc[~frame.index.duplicated(keep="last")]
        if required_rows:
            # Yahoo's shared batch index can be enormous.  Keep a generous
            # safety window, then retain only the requested completed history.
            frame = frame.tail(max(required_rows * 2 + 32, required_rows + 128))
        now = datetime.now(UTC)
        raw = []
        repaired, invalid_dropped = 0, duplicate_rows
        seen_timestamps = set()
        duration = timedelta(seconds=self.SECONDS[timeframe])
        for index, row in frame.iterrows():
            try:
                timestamp = index.to_pydatetime() if hasattr(index, "to_pydatetime") else index
                if not isinstance(timestamp, datetime) or timestamp != timestamp:
                    raise ValueError("invalid timestamp")
                if timestamp.tzinfo is None:
                    timestamp = timestamp.replace(tzinfo=UTC)
                timestamp = timestamp.astimezone(UTC)
            except (AttributeError, OverflowError, TypeError, ValueError):
                invalid_dropped += 1
                continue
            if timestamp + duration > now:
                continue
            if timestamp in seen_timestamps:
                invalid_dropped += 1
                continue
            sanitized = _sanitize_yahoo_row(row)
            if sanitized is None:
                invalid_dropped += 1
                continue
            open_price, high, low, close, volume, was_repaired = sanitized
            repaired += int(was_repaired)
            seen_timestamps.add(timestamp)
            raw.append({"timestamp": timestamp, "open": open_price, "high": high, "low": low, "close": close, "volume": volume, "completed": True})
        valid_before_tail = len(raw)
        if required_rows:
            raw = raw[-required_rows:]
        stats = YFinanceSanitizeStats(
            symbol, timeframe, raw_rows, market_missing, repaired,
            invalid_dropped, valid_before_tail, len(raw),
        )
        self._sanitize_stats[(symbol, timeframe)] = stats
        self._metrics["raw_rows"] += raw_rows
        self._metrics["market_missing_removed"] += market_missing
        self._metrics["invalid_dropped"] += invalid_dropped
        self._metrics["repaired"] += repaired
        self._metrics["cleaned_valid_rows"] += len(raw)
        invalid_ratio = invalid_dropped / max(1, len(frame.index))
        minimum = _minimum_valid(required_rows) if required_rows else 0
        near_minimum = bool(minimum and stats.valid_before_tail <= round(minimum * 1.05))
        if invalid_dropped >= 10 and invalid_ratio >= .05 or near_minimum and invalid_dropped:
            log = LOG.warning
        elif repaired >= 5:
            log = LOG.info
        else:
            log = LOG.debug
        if market_missing or repaired or invalid_dropped:
            log(
                "YF_SANITIZE | symbol=%s | timeframe=%s | raw=%s | market_missing=%s | repaired=%s | invalid_dropped=%s | valid_before_tail=%s | valid_retained=%s",
                symbol, timeframe.value, raw_rows, market_missing, repaired,
                invalid_dropped, stats.valid_before_tail, stats.valid_rows,
            )
        if not raw:
            raise MarketDataUnavailable(f"Yahoo Finance returned only live/incomplete candles for {symbol} {timeframe.value}.")
        return tuple(normalize_candles(raw, symbol=symbol, timeframe=timeframe, provider="yfinance").candles)

    def sanitize_stats(self, symbol: str, timeframe: Timeframe) -> YFinanceSanitizeStats | None:
        return self._sanitize_stats.get((symbol, timeframe))

    def cached_candles(
        self, symbol: str, timeframe: Timeframe, limit: int, *, allow_stale: bool = True,
        minimum_refresh_seconds: int | None = None,
    ) -> tuple[Candle, ...] | None:
        now = datetime.now(UTC)
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute(
                "SELECT fetched_at,expires_at,payload FROM yfinance_cache WHERE symbol=? AND timeframe=? AND candle_limit=?",
                (symbol, timeframe.value, limit),
            ).fetchone()
        if not row:
            self._metrics["cache_misses"] += 1
            return None
        fetched_at, expires_at = datetime.fromisoformat(row[0]), datetime.fromisoformat(row[1])
        usable = allow_stale or expires_at > now or (minimum_refresh_seconds is not None and now - fetched_at < timedelta(seconds=minimum_refresh_seconds))
        if not usable:
            self._metrics["cache_misses"] += 1
            return None
        try:
            candles = tuple(Candle(datetime.fromisoformat(item["timestamp"]), item["open"], item["high"], item["low"], item["close"], item["volume"]) for item in json.loads(row[2]))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            self._metrics["cache_misses"] += 1
            return None
        self._metrics["cache_hits"] += 1
        return candles

    def cache_fetched_at(self, symbol: str, timeframe: Timeframe, limit: int) -> datetime | None:
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute(
                "SELECT fetched_at FROM yfinance_cache WHERE symbol=? AND timeframe=? AND candle_limit=?",
                (symbol, timeframe.value, limit),
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def execution_quality(self, snapshot, *, allow_http: bool = True) -> ExecutionQuality:
        now = datetime.now(UTC)
        ages = [(now - series.latest.timestamp).total_seconds() for series in snapshot.series.values()]
        fresh = bool(ages) and min(ages) <= 7200
        coverage = len(snapshot.series) / 6
        score = min(100, round(45 + coverage * 40 + (15 if fresh else 0)))
        notes = ("Yahoo Finance broker spreadi sağlamaz; işleme girmeden önce güncel spread manuel olarak kontrol edilmeli.",)
        reference_timeframe = next(
            (item for item in (Timeframe.M5, Timeframe.M15, Timeframe.H1) if item in snapshot.series),
            None,
        )
        reference_price = snapshot.get(reference_timeframe).latest.close if reference_timeframe else None
        reference_source = {
            Timeframe.M5: "M5 kapanmış mum", Timeframe.M15: "M15 kapanmış mum",
            Timeframe.H1: "H1 kapanmış mum",
        }.get(reference_timeframe)
        return ExecutionQuality(
            min(score, 70), None, fresh, notes,
            reference_price, reference_source,
            provider="yfinance",
            proxy_type="futures" if snapshot.symbol in YFINANCE_COMMODITY_PROXIES else None,
        )

    def macro_observation(self, symbol: str):
        from .news_macro import MacroObservation
        candles = self.get_completed_candles(symbol, Timeframe.DAILY, 2, minimum_refresh_seconds=int(os.getenv("YFINANCE_MACRO_CACHE_SEC", "7200")))
        if len(candles) < 2:
            raise MarketDataUnavailable(f"{symbol} macro context requires two completed daily candles.")
        previous, latest = candles[-2], candles[-1]
        change = (latest.close / previous.close - 1) * 100 if previous.close else 0.0
        return MacroObservation(symbol, latest.close, change, datetime.now(UTC), "Yahoo Finance kapanmış günlük mumları")

    def reset_scan_metrics(self) -> None:
        self._metrics = _empty_metrics()

    def scan_metrics(self) -> Mapping[str, int | float]:
        return dict(self._metrics)

    def record_analyzer_rows(self, count_or_symbol, count: int | None = None) -> None:
        effective = count_or_symbol if count is None else count
        self._metrics["rows_passed_to_analyzer"] += max(0, int(effective))
        self._metrics["max_rows_per_analyzer_series"] = max(
            self._metrics["max_rows_per_analyzer_series"], max(0, int(effective)),
        )

    def _write_cache(self, symbol: str, timeframe: Timeframe, limit: int, candles: tuple[Candle, ...]) -> None:
        now = datetime.now(UTC)
        seconds = self.SECONDS[timeframe]
        next_boundary = datetime.fromtimestamp(((int(now.timestamp()) // seconds) + 1) * seconds, UTC) + timedelta(seconds=20)
        payload = json.dumps([{"timestamp": item.timestamp.isoformat(), "open": item.open, "high": item.high, "low": item.low, "close": item.close, "volume": item.volume} for item in candles])
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                "INSERT INTO yfinance_cache(symbol,timeframe,candle_limit,fetched_at,expires_at,payload) VALUES(?,?,?,?,?,?) ON CONFLICT(symbol,timeframe,candle_limit) DO UPDATE SET fetched_at=excluded.fetched_at,expires_at=excluded.expires_at,payload=excluded.payload",
                (symbol, timeframe.value, limit, now.isoformat(), next_boundary.isoformat(), payload),
            )
        self._metrics["rows_cached"] += len(candles)
        self._metrics["max_rows_cached"] = max(self._metrics["max_rows_cached"], len(candles))

    def _initialize(self) -> None:
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS yfinance_cache (
                symbol TEXT NOT NULL,timeframe TEXT NOT NULL,candle_limit INTEGER NOT NULL,
                fetched_at TEXT NOT NULL,expires_at TEXT NOT NULL,payload TEXT NOT NULL,
                PRIMARY KEY(symbol,timeframe,candle_limit))"""
            )


def _aggregate(candles: Sequence[Candle], timeframe: Timeframe, size: int) -> tuple[Candle, ...]:
    buckets: dict[datetime, list[Candle]] = {}
    for candle in candles:
        boundary = candle.timestamp.replace(hour=(candle.timestamp.hour // size) * size, minute=0, second=0, microsecond=0)
        buckets.setdefault(boundary, []).append(candle)
    result = []
    for boundary in sorted(buckets):
        group = buckets[boundary]
        if len(group) != size:
            continue
        result.append(Candle(boundary, group[0].open, max(item.high for item in group), min(item.low for item in group), group[-1].close, sum(item.volume or 0 for item in group)))
    return tuple(result)


def _minimum_valid(limit: int) -> int:
    return min(limit, 260) if limit >= 200 else max(1, min(limit, 2))


def _empty_metrics() -> dict[str, int | float]:
    return {
        "cache_hits": 0, "cache_misses": 0, "downloads": 0, "batches": 0,
        "batch_size": max(1, int(os.getenv("YFINANCE_BATCH_SIZE", "8"))),
        "max_workers": max(1, int(os.getenv("YFINANCE_MAX_WORKERS", "3"))),
        "max_batch_tickers": 0,
        "raw_rows": 0, "market_missing_removed": 0, "invalid_dropped": 0,
        "repaired": 0, "cleaned_valid_rows": 0, "rows_cached": 0, "max_rows_cached": 0,
        "rows_passed_to_analyzer": 0, "max_rows_per_analyzer_series": 0,
        "cold_start_seconds": 0.0,
        "yfinance_weekly_seconds": 0.0, "yfinance_daily_seconds": 0.0,
        "yfinance_h1_seconds": 0.0, "yfinance_m15_seconds": 0.0,
        "yfinance_m5_seconds": 0.0,
    }


def _select_ticker_frame(frame, ticker: str, ticker_count: int):
    """Extract one ticker from either yfinance MultiIndex column orientation."""
    if ticker_count == 1 and not hasattr(frame.columns, "levels"):
        return frame.copy()
    if not hasattr(frame.columns, "levels"):
        raise MarketDataUnavailable("Yahoo batch response did not identify individual tickers.")
    level0 = set(str(item) for item in frame.columns.get_level_values(0))
    level1 = set(str(item) for item in frame.columns.get_level_values(1))
    if ticker in level0:
        return frame[ticker].copy()
    if ticker in level1:
        return frame.xs(ticker, axis=1, level=1).copy()
    raise MarketDataUnavailable(f"Yahoo batch response omitted {ticker}.")


def _is_transient_yahoo_error(error: object) -> bool:
    """Identify only bounded-retry Yahoo transport/rate-limit failures."""
    text = f"{type(error).__name__} {error}".lower()
    return any(token in text for token in (
        "yfratelimiterror", "too many requests", "rate limit", "429",
        "timeout", "timed out", "connection reset", "connection error",
        "temporarily unavailable", "temporary failure",
    ))


def _yfinance_transient_failures(tickers: Sequence[str]) -> dict[str, str]:
    """Read yfinance's per-ticker failure registry after one batch call."""
    try:
        from yfinance import shared
        errors = getattr(shared, "_ERRORS", {}) or {}
    except Exception:
        return {}
    normalized = {str(key).upper(): value for key, value in errors.items()}
    return {
        ticker.upper(): str(normalized[ticker.upper()])
        for ticker in tickers
        if ticker.upper() in normalized
        and _is_transient_yahoo_error(normalized[ticker.upper()])
    }


def _scalar(value) -> float:
    if hasattr(value, "iloc"):
        value = value.iloc[0]
    return float(value)


def _optional_scalar(value) -> float | None:
    if value is None:
        return None
    try:
        return _scalar(value)
    except (TypeError, ValueError):
        return None


def _sanitize_yahoo_row(row):
    """Return repaired finite OHLCV or None for an unsafe Yahoo row."""
    try:
        open_price = _scalar(row["Open"])
        high = _scalar(row["High"])
        low = _scalar(row["Low"])
        close = _scalar(row["Close"])
    except (KeyError, OverflowError, TypeError, ValueError):
        return None
    values = (open_price, high, low, close)
    if not all(math.isfinite(value) and value > 0 for value in values):
        return None
    minimum, maximum = min(values), max(values)
    max_ratio = max(1.01, float(os.getenv("YFINANCE_MAX_OHLC_RATIO", "10")))
    if maximum / minimum > max_ratio:
        return None
    tolerance = max(0.0, float(os.getenv("YFINANCE_OHLC_REPAIR_TOLERANCE_RATIO", "0.001")))
    expected_high = max(open_price, close)
    expected_low = min(open_price, close)
    repaired = False
    if high < expected_high:
        if (expected_high - high) / expected_high > tolerance:
            return None
        high = expected_high
        repaired = True
    if low > expected_low:
        if (low - expected_low) / expected_low > tolerance:
            return None
        low = expected_low
        repaired = True
    if high < low or not all(math.isfinite(value) and value > 0 for value in (open_price, high, low, close)):
        return None
    volume = _optional_scalar(row.get("Volume"))
    if volume is not None and (not math.isfinite(volume) or volume < 0):
        volume = None
    return open_price, high, low, close, volume, repaired
