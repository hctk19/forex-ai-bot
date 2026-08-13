"""Persistent, closed-candle Yahoo Finance provider for forex and indices."""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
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
    repaired: int
    dropped: int
    valid_rows: int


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
    "FRA40": "^FCHI", "EU50": "^STOXX50E", "AUS200": "^AXJO", "HK50": "^HSI", "RUS2000": "^RUT",
    "USD/NOK": "NOK=X", "USD/SEK": "SEK=X", "EUR/SEK": "EURSEK=X",
    "BTC/USD": "BTC-USD", "ETH/USD": "ETH-USD",
    "DXY": "DX-Y.NYB", "US10Y": "^TNX", "VIX": "^VIX",
}


class YFinanceProvider:
    """Implements the V2 provider contract without consuming TwelveData budget."""

    INTERVALS = {
        Timeframe.WEEKLY: ("1wk", "10y"), Timeframe.DAILY: ("1d", "2y"),
        Timeframe.H1: ("1h", "730d"), Timeframe.M15: ("15m", "60d"),
        Timeframe.M5: ("5m", "60d"),
    }
    SECONDS = {
        Timeframe.WEEKLY: 604800, Timeframe.DAILY: 86400, Timeframe.H4: 14400,
        Timeframe.H1: 3600, Timeframe.M15: 900, Timeframe.M5: 300,
    }

    def __init__(self, *, cache_path: str | Path | None = None) -> None:
        state_dir = Path(os.getenv("V2_STATE_DIR", "."))
        self.cache_path = Path(cache_path) if cache_path else state_dir / "yfinance_cache.sqlite3"
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._metrics = {"cache_hits": 0, "cache_misses": 0, "downloads": 0}
        self._sanitize_stats: dict[tuple[str, Timeframe], YFinanceSanitizeStats] = {}
        self._initialize()

    def get_completed_candles(
        self, symbol: str, timeframe: Timeframe, limit: int, *, minimum_refresh_seconds: int | None = None,
    ) -> Sequence[Candle]:
        minimum_valid = 200 if limit >= 200 else max(1, min(limit, 2))
        cached = self.cached_candles(symbol, timeframe, limit, allow_stale=False, minimum_refresh_seconds=minimum_refresh_seconds)
        if cached is not None and len(cached) >= minimum_valid:
            return cached
        if timeframe == Timeframe.H4:
            hourly = self.get_completed_candles(symbol, Timeframe.H1, max(limit * 4 + 8, limit), minimum_refresh_seconds=minimum_refresh_seconds)
            self._write_cache(symbol, Timeframe.H1, limit, tuple(hourly[-limit:]))
            candles = _aggregate(hourly, timeframe, 4)[-limit:]
        else:
            ticker = self.yahoo_symbol(symbol)
            interval, period = self.INTERVALS[timeframe]
            frame = self._download(ticker, interval, period)
            candles = self._normalize_frame(symbol, timeframe, frame)[-limit:]
        if len(candles) < minimum_valid:
            raise MarketDataUnavailable(f"{symbol} {timeframe.value} has no completed Yahoo Finance candles.")
        self._write_cache(symbol, timeframe, limit, tuple(candles))
        return tuple(candles)

    def prepare_scan(self, refresh_policies: Mapping[str, Mapping[Timeframe, int]], *, limit: int = 260) -> None:
        """Refresh due Yahoo symbols in bounded multi-ticker downloads before analysis."""
        batch_size = max(1, int(os.getenv("YFINANCE_BATCH_SIZE", "50")))
        for timeframe in (Timeframe.WEEKLY, Timeframe.DAILY, Timeframe.H1, Timeframe.M15, Timeframe.M5):
            due = []
            cache_limit = max(limit * 4 + 8, limit) if timeframe == Timeframe.H1 else limit
            for symbol, policy in refresh_policies.items():
                if self.cached_candles(
                    symbol, timeframe, cache_limit, allow_stale=False,
                    minimum_refresh_seconds=policy.get(timeframe),
                ) is None:
                    due.append(symbol)
            for offset in range(0, len(due), batch_size):
                self._refresh_batch(due[offset:offset + batch_size], timeframe, limit)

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
            self._refresh_batch(due, Timeframe.DAILY, 2)

    def _refresh_batch(self, symbols: Sequence[str], timeframe: Timeframe, limit: int) -> None:
        if not symbols:
            return
        tickers = tuple(self.yahoo_symbol(symbol) for symbol in symbols)
        interval, period = self.INTERVALS[timeframe]
        try:
            frame = self._download_batch(tickers, interval, period)
        except Exception as exc:
            LOG.warning("Yahoo batch unavailable interval=%s assets=%s error=%s", interval, len(symbols), exc)
            return
        for symbol, ticker in zip(symbols, tickers):
            try:
                selected = _select_ticker_frame(frame, ticker, len(tickers))
                candles = self._normalize_frame(symbol, timeframe, selected)
                minimum_valid = 200 if limit >= 200 else max(1, min(limit, 2))
                if len(candles) < minimum_valid:
                    LOG.warning("Yahoo sanitized history insufficient symbol=%s timeframe=%s valid=%s required=%s", symbol, timeframe.value, len(candles), minimum_valid)
                    continue
                if timeframe == Timeframe.H1:
                    hourly_limit = max(limit * 4 + 8, limit)
                    hourly = tuple(candles[-hourly_limit:])
                    self._write_cache(symbol, Timeframe.H1, hourly_limit, hourly)
                    self._write_cache(symbol, Timeframe.H1, limit, tuple(hourly[-limit:]))
                    h4 = _aggregate(hourly, Timeframe.H4, 4)[-limit:]
                    if h4:
                        self._write_cache(symbol, Timeframe.H4, limit, tuple(h4))
                else:
                    self._write_cache(symbol, timeframe, limit, tuple(candles[-limit:]))
            except Exception as exc:
                LOG.warning("Yahoo batch asset unavailable symbol=%s interval=%s error=%s", symbol, interval, exc)

    def yahoo_symbol(self, symbol: str) -> str:
        try:
            return YFINANCE_SYMBOLS[symbol]
        except KeyError as exc:
            raise MarketDataUnavailable(f"No Yahoo Finance catalogue mapping for {symbol}.") from exc

    def _download(self, ticker: str, interval: str, period: str):
        import yfinance as yf
        self._metrics["downloads"] += 1
        return yf.download(ticker, interval=interval, period=period, progress=False, auto_adjust=False, threads=False)

    def _download_batch(self, tickers: Sequence[str], interval: str, period: str):
        import yfinance as yf
        self._metrics["downloads"] += 1
        return yf.download(
            list(tickers), interval=interval, period=period, progress=False,
            auto_adjust=False, threads=False, group_by="column",
        )

    def _normalize_frame(self, symbol: str, timeframe: Timeframe, frame) -> tuple[Candle, ...]:
        if frame is None or getattr(frame, "empty", True):
            raise MarketDataUnavailable(f"Yahoo Finance returned no data for {symbol} {timeframe.value}.")
        if hasattr(frame.columns, "levels"):
            frame.columns = frame.columns.get_level_values(0)
        now = datetime.now(UTC)
        raw = []
        repaired = dropped = 0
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
                dropped += 1
                continue
            if timestamp + duration > now:
                continue
            if timestamp in seen_timestamps:
                dropped += 1
                continue
            sanitized = _sanitize_yahoo_row(row)
            if sanitized is None:
                dropped += 1
                continue
            open_price, high, low, close, volume, was_repaired = sanitized
            repaired += int(was_repaired)
            seen_timestamps.add(timestamp)
            raw.append({"timestamp": timestamp, "open": open_price, "high": high, "low": low, "close": close, "volume": volume, "completed": True})
        stats = YFinanceSanitizeStats(symbol, timeframe, len(frame.index), repaired, dropped, len(raw))
        self._sanitize_stats[(symbol, timeframe)] = stats
        if repaired or dropped:
            LOG.warning(
                "YF_SANITIZE | symbol=%s | timeframe=%s | raw_rows=%s | repaired=%s | dropped=%s | valid_rows=%s",
                symbol, timeframe.value, stats.raw_rows, repaired, dropped, stats.valid_rows,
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
        return ExecutionQuality(min(score, 70), None, fresh, notes)

    def macro_observation(self, symbol: str):
        from .news_macro import MacroObservation
        candles = self.get_completed_candles(symbol, Timeframe.DAILY, 2, minimum_refresh_seconds=int(os.getenv("YFINANCE_MACRO_CACHE_SEC", "7200")))
        if len(candles) < 2:
            raise MarketDataUnavailable(f"{symbol} macro context requires two completed daily candles.")
        previous, latest = candles[-2], candles[-1]
        change = (latest.close / previous.close - 1) * 100 if previous.close else 0.0
        return MacroObservation(symbol, latest.close, change, datetime.now(UTC), "Yahoo Finance kapanmış günlük mumları")

    def reset_scan_metrics(self) -> None:
        self._metrics = {"cache_hits": 0, "cache_misses": 0, "downloads": 0}

    def scan_metrics(self) -> Mapping[str, int]:
        return dict(self._metrics)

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
