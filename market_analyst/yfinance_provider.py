"""Persistent, closed-candle Yahoo Finance provider for forex and indices."""

from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import time
import tempfile
import threading
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Mapping, Sequence

from .decision import ExecutionQuality
from .market_data import MarketDataUnavailable, evaluate_freshness, normalize_candles
from .models import Candle, Timeframe


LOG = logging.getLogger("market_analyst.yfinance")
_SDK_LOCK = threading.RLock()
_SDK_CACHE_MODULE = None


def _configure_sdk_cache(yf):
    global _SDK_CACHE_MODULE
    if _SDK_CACHE_MODULE is yf:
        return
    configure = getattr(yf, 'set_tz_cache_location', None)
    if callable(configure):
        configure(tempfile.mkdtemp(prefix='forex-yfinance-'))
    _SDK_CACHE_MODULE = yf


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
    "EUR/NOK": "EURNOK=X", "GBP/SEK": "GBPSEK=X",
    "BTC/USD": "BTC-USD", "ETH/USD": "ETH-USD",
    "DXY": "DX-Y.NYB", "US10Y": "^TNX", "VIX": "^VIX",
}

@dataclass(frozen=True)
class YFinanceCommodityProxy:
    ticker: str
    underlying: str


# Audited Yahoo fallback catalogue.  Every series is an exchange-traded
# futures proxy; none is presented as the IG spot/CFD instrument itself.
YFINANCE_COMMODITY_CATALOGUE: Mapping[str, YFinanceCommodityProxy] = {
    "XAU/USD": YFinanceCommodityProxy("GC=F", "COMEX Gold futures"),
    "XAG/USD": YFinanceCommodityProxy("SI=F", "COMEX Silver futures"),
    "WTI": YFinanceCommodityProxy("CL=F", "NYMEX WTI Crude Oil futures"),
    "BRENT": YFinanceCommodityProxy("BZ=F", "ICE Brent Crude futures"),
    "NATGAS": YFinanceCommodityProxy("NG=F", "NYMEX Henry Hub Natural Gas futures"),
}
YFINANCE_COMMODITY_PROXIES: Mapping[str, str] = {
    symbol: item.ticker for symbol, item in YFINANCE_COMMODITY_CATALOGUE.items()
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
        self._fx_minute_cache = {}
        self._rate_limit_until = 0.0
        self._rate_limit_reason: str | None = None
        self._recovery_probe_used = False
        self._scan_refresh: dict[tuple[str, Timeframe], str] = {}
        self._scan_success_depth: dict[tuple[str, Timeframe], int] = {}
        self._scan_cache_used: dict[tuple[str, Timeframe], bool] = {}
        self._circuit_skip_logs: set[tuple[str, Timeframe]] = set()
        self._initialize()

    def get_completed_candles(
        self, symbol: str, timeframe: Timeframe, limit: int, *, minimum_refresh_seconds: int | None = None,
    ) -> Sequence[Candle]:
        guarded_hourly=(timeframe==Timeframe.H1 and callable(getattr(self,"_split_request_guard",None)))
        if guarded_hourly:
            cached=self.cached_candles(symbol,timeframe,limit,allow_stale=True)
            if cached:
                repaired=self._complete_hourly_from_cached_m5(symbol,tuple(cached),limit)
                if repaired is not None:return repaired
        candles=self._get_completed_candles(symbol,timeframe,limit,minimum_refresh_seconds=minimum_refresh_seconds)
        if (symbol in {"USD/NOK", "USD/SEK"} and timeframe in {Timeframe.M5, Timeframe.M15}
                and callable(getattr(self, "_split_request_guard", None))
                and os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED", "false").lower() == "true"):
            candles = self._restore_fx_interior(symbol, timeframe, candles, limit)
        if guarded_hourly:
            repaired=self._complete_hourly_from_cached_m5(symbol,tuple(candles),limit)
            if repaired is not None:return repaired
        return candles

    def _restore_fx_interior(self, symbol, timeframe, candles, limit):
        """Fill recent interior gaps only from a complete same-ticker Yahoo minute series."""
        now = datetime.now(UTC)
        step = timedelta(seconds=self.SECONDS[timeframe])
        if not candles or not timedelta(0) <= now - candles[-1].timestamp - step <= step:
            return candles
        wanted = set()
        tail = candles[-13:]
        for left, right in zip(tail, tail[1:]):
            delta = right.timestamp - left.timestamp
            if right.timestamp < now - timedelta(hours=2) or not step < delta <= timedelta(minutes=35):
                continue
            if delta % step or int(left.timestamp.timestamp()) % int(step.total_seconds()):
                continue
            wanted.update(left.timestamp + i * step for i in range(1, delta // step))
        if not wanted:
            return candles
        cached_at, minutes = self._fx_minute_cache.get(symbol, (None, {}))
        if cached_at is None or now - cached_at >= timedelta(minutes=15):
            if self._rate_limit_reason:
                return candles
            ticker = self.yahoo_symbol(symbol)
            minutes = {}
            self._fx_minute_cache[symbol] = (now, minutes)
            try:
                self._metrics["downloads"] += 1
                raw = self._download(ticker, "1m", "1d")
                frame = _select_ticker_frame(raw, ticker, 1)
                for index, row in frame.tail(240).iterrows():
                    stamp = index.to_pydatetime()
                    if stamp.utcoffset() is None or stamp.second or stamp.microsecond:
                        continue
                    stamp = stamp.astimezone(UTC)
                    # Duplicated minute timestamps are ambiguous for aggregation.
                    if stamp in minutes:
                        minutes[stamp] = None
                        continue
                    values = _sanitize_yahoo_row(row)
                    minutes[stamp] = values[:4] if values and not values[-1] else None
            except Exception as exc:
                minutes.clear()
                if _is_yahoo_rate_limit_error(exc):
                    self._open_rate_limit_circuit()
                LOG.info("YF_MINUTE_REPAIR_UNAVAILABLE | symbol=%s | reason=%s", symbol, type(exc).__name__)
                return candles
        additions = []
        for stamp in sorted(wanted):
            rows = [minutes.get(stamp + timedelta(minutes=i)) for i in range(step // timedelta(minutes=1))]
            if all(rows):
                additions.append(Candle(stamp, rows[0][0], max(r[1] for r in rows),
                                        min(r[2] for r in rows), rows[-1][3]))
        if not additions:
            return candles
        LOG.info("YF_MINUTE_GAP_REPAIR | symbol=%s | timeframe=%s | recovered=%s | missing=%s",
                 symbol, timeframe.value, len(additions), len(wanted) - len(additions))
        return tuple(sorted((*candles, *additions), key=lambda c: c.timestamp))[-limit:]

    def _complete_hourly_from_cached_m5(self,symbol,native,limit):
        from .forex_history import complete_yahoo_hourly,recent_valid
        now=datetime.now(UTC)
        if recent_valid(native,3600,now):return None
        m5=self.cached_candles(symbol,Timeframe.M5,260,allow_stale=True) or ()
        joined,repaired=complete_yahoo_hourly(symbol,native,m5,now)
        if not repaired:
            expected=datetime.fromtimestamp((int(now.timestamp())//3600-1)*3600,tz=UTC)
            seen={b.timestamp for b in m5}
            observed=sum(expected+timedelta(minutes=5*i) in seen for i in range(12))
            LOG.info("YF_H1_COMPLETE_M5_WAIT | symbol=%s | native_latest=%s | expected_hour=%s | observed_m5=%s/12 | cached_m5_rows=%s",
                     symbol,native[-1].timestamp.isoformat() if native else "none",expected.isoformat(),observed,len(m5))
            return None
        self._write_cache(symbol,Timeframe.H1,limit,joined)
        self._mark_scan_success(symbol,Timeframe.H1,limit)
        origins=getattr(self,"_hourly_m5_origins",None)
        if origins is None:self._hourly_m5_origins=set();origins=self._hourly_m5_origins
        origins.add(symbol)
        LOG.info("YF_H1_COMPLETE_M5_RECOVERY | symbol=%s | latest=%s | rows=%s | extra_http=0 | complete_groups_only=true",
                 symbol,joined[-1].timestamp.isoformat(),len(joined))
        return joined

    def _get_completed_candles(
        self, symbol: str, timeframe: Timeframe, limit: int, *, minimum_refresh_seconds: int | None = None,
    ) -> Sequence[Candle]:
        minimum_valid = _minimum_valid(limit)
        key = (symbol, timeframe)
        cached = self.cached_candles(symbol, timeframe, limit, allow_stale=False, minimum_refresh_seconds=minimum_refresh_seconds)
        if cached is not None and len(cached) >= minimum_valid:
            self._scan_cache_used[key] = True
            scan_result = self._scan_refresh.get(key)
            if scan_result is not None and scan_result != "SUCCESS":
                LOG.info(
                    "YF_CACHE_FALLBACK | symbol=%s | timeframe=%s | reason=%s",
                    symbol, timeframe.value, scan_result,
                )
            return cached
        scan_result = self._scan_refresh.get(key)
        if scan_result is not None and scan_result != "SUCCESS":
            return self._stale_cache_or_unavailable(
                symbol, timeframe, limit, minimum_valid,
                reason=scan_result,
            )
        if scan_result == "SUCCESS":
            # Only a fetch at this depth (or deeper) during the current scan
            # may authorize in-scan reuse without another wall-clock freshness
            # check. A shallow success must never promote an old deep cache.
            if self._scan_success_depth.get(key, 0) >= limit:
                in_scan_cached = self.cached_candles(
                    symbol, timeframe, limit, allow_stale=True,
                    minimum_refresh_seconds=minimum_refresh_seconds,
                )
                if in_scan_cached is not None and len(in_scan_cached) >= minimum_valid:
                    self._scan_cache_used[key] = True
                    return in_scan_cached
            # A successful shallower request is not evidence that this deeper
            # request was satisfied. Exact/superset cache lookup above already
            # failed, so allow one bounded depth upgrade in this scan.
            LOG.info(
                "YF_CACHE_DEPTH | symbol=%s | timeframe=%s | requested=%s | "
                "scan_result=SUCCESS | sufficient_cache=false | action=DEEPER_FETCH",
                symbol, timeframe.value, limit,
            )
        if timeframe == Timeframe.H4:
            source_limit = max(H1_FOR_H4_HISTORY, limit) if limit >= 200 else max(limit * 4 + 8, limit)
            hourly = self.get_completed_candles(symbol, Timeframe.H1, source_limit, minimum_refresh_seconds=minimum_refresh_seconds)
            candles = _aggregate(hourly, timeframe, 4)[-limit:]
            if len(candles) < minimum_valid:
                self._scan_refresh[key] = "H4_RESAMPLE_INSUFFICIENT_VALID_CANDLES"
                return self._stale_cache_or_unavailable(
                    symbol, timeframe, limit, minimum_valid,
                    reason="H4_RESAMPLE_INSUFFICIENT_VALID_CANDLES",
                    detail=f"source_h1={len(hourly)} aggregated_h4={len(candles)} required={minimum_valid}",
                )
            self._write_cache(symbol, Timeframe.H1, REQUIRED_HISTORY[Timeframe.H1], tuple(hourly[-REQUIRED_HISTORY[Timeframe.H1]:]))
            if limit != REQUIRED_HISTORY[Timeframe.H1]:
                self._write_cache(symbol, Timeframe.H1, limit, tuple(hourly[-limit:]))
        else:
            if not self._network_permitted(symbol, timeframe):
                return self._stale_cache_or_unavailable(
                    symbol, timeframe, limit, minimum_valid,
                    reason="SKIPPED_CIRCUIT",
                )
            ticker = self.yahoo_symbol(symbol)
            interval, _ = self.INTERVALS[timeframe]
            period = self._history_period(symbol, timeframe, limit)
            self._metrics["downloads"] += 1
            try:
                frame = self._download(ticker, interval, period)
            except Exception as exc:
                if _is_yahoo_rate_limit_error(exc):
                    self._open_rate_limit_circuit()
                    self._scan_refresh[key] = "RATE_LIMITED"
                else:
                    self._scan_refresh[key] = "UNAVAILABLE"
                return self._stale_cache_or_unavailable(
                    symbol, timeframe, limit, minimum_valid,
                    reason=self._scan_refresh[key], detail=exc,
                )
            try:
                candles = self._normalize_frame(
                    symbol, timeframe, frame, required_rows=limit,
                )[-limit:]
            except MarketDataUnavailable as exc:
                reason = (
                    "INSUFFICIENT_COMPLETED_H1_ROWS_FOR_H4"
                    if timeframe == Timeframe.H1 and limit >= H1_FOR_H4_HISTORY
                    else "YFINANCE_SANITIZE_UNAVAILABLE"
                )
                self._scan_refresh[key] = reason
                return self._stale_cache_or_unavailable(
                    symbol, timeframe, limit, minimum_valid,
                    reason=reason, detail=exc,
                )
        if len(candles) < minimum_valid:
            reason = (
                "INSUFFICIENT_COMPLETED_H1_ROWS_FOR_H4"
                if timeframe == Timeframe.H1 and limit >= H1_FOR_H4_HISTORY
                else "INSUFFICIENT_COMPLETED_ROWS"
            )
            self._scan_refresh[key] = reason
            return self._stale_cache_or_unavailable(
                symbol, timeframe, limit, minimum_valid, reason=reason,
                detail=f"valid={len(candles)} required={minimum_valid}",
            )
        self._write_cache(symbol, timeframe, limit, tuple(candles))
        self._mark_scan_success(symbol, timeframe, limit)
        self._recover_rate_limit_circuit()
        return tuple(candles)

    def prepare_scan(self, refresh_policies: Mapping[str, Mapping[Timeframe, int]], *, limit: int | None = None) -> None:
        """Refresh due Yahoo symbols in bounded multi-ticker downloads before analysis."""
        started = time.monotonic()
        batch_size = max(1, int(os.getenv("YFINANCE_BATCH_SIZE", "8")))
        max_workers = 1
        self._metrics["batch_size"] = batch_size
        self._metrics["max_workers"] = max_workers
        # Spend bounded download units on entry data before optional context.
        order = ((Timeframe.M5, Timeframe.M15, Timeframe.H1, Timeframe.DAILY, Timeframe.WEEKLY)
                 if callable(getattr(self,"_split_request_guard",None)) else
                 (Timeframe.WEEKLY, Timeframe.DAILY, Timeframe.H1, Timeframe.M15, Timeframe.M5))
        for timeframe in order:
            stage_started = time.monotonic()
            due_by_period: dict[str, list[str]] = {}
            target_limit = (limit or REQUIRED_HISTORY[timeframe])
            cache_limit = max(H1_FOR_H4_HISTORY, REQUIRED_HISTORY[Timeframe.H1]) if timeframe == Timeframe.H1 and limit is None else target_limit
            for symbol, policy in refresh_policies.items():
                if (symbol in getattr(self,"_split_excluded_primary",())
                        and timeframe in {Timeframe.M5,Timeframe.M15,Timeframe.H1}):
                    continue
                if self.cached_candles(
                    symbol, timeframe, cache_limit, allow_stale=False,
                    minimum_refresh_seconds=policy.get(timeframe),
                ) is None:
                    period = self._history_period(symbol, timeframe, target_limit)
                    due_by_period.setdefault(period, []).append(symbol)
            for period, due in due_by_period.items():
                for offset in range(0, len(due), batch_size):
                    self._refresh_batch(due[offset:offset + batch_size], timeframe, target_limit, period=period)
                    if self._network_blocked():
                        break
                if self._network_blocked():
                    break
            stage_name = {
                Timeframe.WEEKLY: "yfinance_weekly", Timeframe.DAILY: "yfinance_daily",
                Timeframe.H1: "yfinance_h1", Timeframe.M15: "yfinance_m15", Timeframe.M5: "yfinance_m5",
            }[timeframe]
            seconds = round(time.monotonic() - stage_started, 4)
            self._metrics[f"{stage_name}_seconds"] = seconds
            LOG.info("SCAN_STAGE | stage=%s | seconds=%.4f", stage_name, seconds)
        self._metrics["cold_start_seconds"] = round(time.monotonic() - started, 4)

    def prepare_m5_refresh(
        self, symbols: Sequence[str], expected: datetime, *, limit: int | None = None,
    ) -> Mapping[str, tuple[str, ...]]:
        """Batch-refresh only M5 after a new in-scan candle boundary."""
        now = datetime.now(UTC)
        requested = tuple(
            symbol for symbol in symbols if _yahoo_market_is_open(symbol, now)
        )
        target_limit = limit or REQUIRED_HISTORY[Timeframe.M5]
        batch_size = max(1, int(os.getenv("YFINANCE_BATCH_SIZE", "8")))
        by_period: dict[str, list[str]] = {}
        for symbol in requested:
            by_period.setdefault(
                self._history_period(symbol, Timeframe.M5, target_limit), [],
            ).append(symbol)
        for period, due in by_period.items():
            for offset in range(0, len(due), batch_size):
                self._refresh_batch(
                    due[offset:offset + batch_size], Timeframe.M5,
                    target_limit, period=period,
                )
        updated = []
        failed = []
        for symbol in requested:
            cached = self.cached_candles(
                symbol, Timeframe.M5, target_limit, allow_stale=True,
            )
            if cached and cached[-1].timestamp >= expected:
                updated.append(symbol)
            else:
                failed.append(symbol)
        return {
            "requested": requested,
            "updated": tuple(updated),
            "failed": tuple(failed),
        }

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
        if not self._network_permitted(symbols[0], timeframe):
            for symbol in symbols:
                self._mark_circuit_skip(symbol, timeframe)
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
            result = "RATE_LIMITED" if _is_yahoo_rate_limit_error(exc) else "UNAVAILABLE"
            if result == "RATE_LIMITED":
                self._open_rate_limit_circuit()
            for symbol in symbols:
                self._scan_refresh[(symbol, timeframe)] = result
            LOG.warning("Yahoo batch unavailable interval=%s assets=%s error=%s", interval, len(symbols), exc)
            return
        rate_limited_tickers = {
            ticker for ticker, reason in self._last_batch_failures.items()
            if _is_yahoo_rate_limit_error(reason)
        }
        if rate_limited_tickers:
            self._open_rate_limit_circuit()
            for symbol, ticker in zip(symbols, tickers):
                if ticker.upper() in rate_limited_tickers:
                    self._scan_refresh[(symbol, timeframe)] = "RATE_LIMITED"
                    continue
                try:
                    stored = self._store_downloaded_frame(
                        symbol, ticker, timeframe, limit, frame, ticker_count=len(tickers),
                    )
                    self._mark_stored_scan_success(symbol, stored)
                except Exception:
                    self._scan_refresh[(symbol, timeframe)] = "UNAVAILABLE"
            return
        stored_any = False
        for symbol, ticker in zip(symbols, tickers):
            try:
                stored = self._store_downloaded_frame(
                    symbol, ticker, timeframe, limit, frame, ticker_count=len(tickers),
                )
                self._mark_stored_scan_success(symbol, stored)
                stored_any = True
            except Exception as exc:
                transient = self._last_batch_failures.get(ticker.upper())
                if transient and _is_transient_yahoo_error(transient):
                    self._retry_failed_symbol(
                        symbol, ticker, timeframe, limit, period, transient,
                    )
                else:
                    self._scan_refresh[(symbol, timeframe)] = "UNAVAILABLE"
                    LOG.warning("Yahoo batch asset unavailable symbol=%s interval=%s error=%s", symbol, interval, exc)
        if stored_any:
            self._recover_rate_limit_circuit()

    def _store_downloaded_frame(
        self, symbol: str, ticker: str, timeframe: Timeframe, limit: int,
        frame, *, ticker_count: int,
    ) -> Mapping[Timeframe, int]:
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
            stored = {Timeframe.H1: source_limit}
            h1_limit = limit if limit < REQUIRED_HISTORY[Timeframe.H1] else REQUIRED_HISTORY[Timeframe.H1]
            self._write_cache(symbol, Timeframe.H1, h1_limit, tuple(hourly[-h1_limit:]))
            h4_limit = limit if limit < REQUIRED_HISTORY[Timeframe.H4] else REQUIRED_HISTORY[Timeframe.H4]
            h4 = _aggregate(hourly, Timeframe.H4, 4)[-h4_limit:]
            if len(h4) >= _minimum_valid(h4_limit):
                self._write_cache(symbol, Timeframe.H4, h4_limit, tuple(h4))
                stored[Timeframe.H4] = h4_limit
            return stored
        else:
            self._write_cache(symbol, timeframe, limit, tuple(candles[-limit:]))
            return {timeframe: limit}

    def _retry_failed_symbol(
        self, symbol: str, ticker: str, timeframe: Timeframe, limit: int,
        period: str, reason: str,
    ) -> bool:
        if _is_yahoo_rate_limit_error(reason):
            self._open_rate_limit_circuit()
            self._scan_refresh[(symbol, timeframe)] = "RATE_LIMITED"
            return False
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
                stored = self._store_downloaded_frame(
                    symbol, ticker, timeframe, limit, frame, ticker_count=1,
                )
                self._mark_stored_scan_success(symbol, stored)
                self._recover_rate_limit_circuit()
                return True
            except Exception as exc:
                reason = str(exc)
                if _is_yahoo_rate_limit_error(exc):
                    self._open_rate_limit_circuit()
                    self._scan_refresh[(symbol, timeframe)] = "RATE_LIMITED"
                    break
                if not _is_transient_yahoo_error(exc):
                    break
        source_limit = (
            H1_FOR_H4_HISTORY
            if timeframe == Timeframe.H1 and limit >= REQUIRED_HISTORY[Timeframe.H1]
            else limit
        )
        cached = self.cached_candles(symbol, timeframe, source_limit, allow_stale=True)
        if cached is not None and len(cached) >= _minimum_valid(source_limit):
            self._scan_cache_used[(symbol, timeframe)] = True
            LOG.info("YF_CACHE_FALLBACK | symbol=%s | timeframe=%s", symbol, timeframe.value)
            return True
        LOG.warning(
            "YF_UNAVAILABLE | symbol=%s | timeframe=%s | reason=RATE_LIMITED",
            symbol, timeframe.value,
        )
        return False

    def _stale_cache_or_unavailable(
        self, symbol: str, timeframe: Timeframe, limit: int, minimum_valid: int,
        *, reason: str, detail: object | None = None,
    ) -> tuple[Candle, ...]:
        cached = self.cached_candles(symbol, timeframe, limit, allow_stale=True)
        if cached is not None and len(cached) >= minimum_valid:
            self._scan_cache_used[(symbol, timeframe)] = True
            LOG.info(
                "YF_CACHE_FALLBACK | symbol=%s | timeframe=%s | reason=%s",
                symbol, timeframe.value, reason,
            )
            return cached
        suffix = f" | detail={detail}" if detail is not None else ""
        raise MarketDataUnavailable(
            f"YF_DATA_UNAVAILABLE | symbol={symbol} | timeframe={timeframe.value} "
            f"| reason={reason}{suffix}"
        )

    def _network_blocked(self) -> bool:
        if not self._rate_limit_reason:
            return False
        return time.monotonic() < self._rate_limit_until or self._recovery_probe_used

    def _network_permitted(self, symbol: str, timeframe: Timeframe) -> bool:
        if not self._rate_limit_reason:
            return True
        if time.monotonic() < self._rate_limit_until or self._recovery_probe_used:
            self._mark_circuit_skip(symbol, timeframe)
            return False
        # Cooldown elapsed: permit exactly one probe during this scan.
        self._recovery_probe_used = True
        return True

    def _open_rate_limit_circuit(self) -> None:
        seconds = max(1, int(os.getenv("YF_RATE_LIMIT_CIRCUIT_SECONDS", "300")))
        already_open = self._rate_limit_reason == "RATE_LIMITED" and time.monotonic() < self._rate_limit_until
        self._rate_limit_reason = "RATE_LIMITED"
        self._rate_limit_until = time.monotonic() + seconds
        self._recovery_probe_used = True
        if not already_open:
            LOG.warning(
                "YF_CIRCUIT_OPEN | reason=RATE_LIMITED | cooldown_seconds=%s",
                seconds,
            )

    def _recover_rate_limit_circuit(self) -> None:
        if not self._rate_limit_reason:
            return
        self._rate_limit_reason = None
        self._rate_limit_until = 0.0
        self._recovery_probe_used = False
        LOG.info("YF_CIRCUIT_RECOVERED | reason=SUCCESSFUL_FETCH")

    def _mark_circuit_skip(self, symbol: str, timeframe: Timeframe) -> None:
        self._scan_refresh[(symbol, timeframe)] = "SKIPPED_CIRCUIT"
        self._metrics["circuit_skips"] += 1
        key = (symbol, timeframe)
        if len(self._circuit_skip_logs) < 5 and key not in self._circuit_skip_logs:
            self._circuit_skip_logs.add(key)
            LOG.info(
                "YF_CIRCUIT_SKIP | symbol=%s | timeframe=%s | reason=RATE_LIMITED",
                symbol, timeframe.value,
            )

    def freshness_metadata(
        self, symbol: str, timeframe: Timeframe, limit: int,
        *, freshness_limit_seconds: int | None = None,
    ) -> Mapping[str, object]:
        now = datetime.now(UTC)
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute(
                "SELECT payload FROM yfinance_cache WHERE symbol=? AND timeframe=? AND candle_limit=?",
                (symbol, timeframe.value, limit),
            ).fetchone()
        latest = None
        if row:
            try:
                items = json.loads(row[0])
                if items:
                    latest = datetime.fromisoformat(items[-1]["timestamp"])
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                latest = None
        market_open = _yahoo_market_is_open(symbol, now)
        expected = _expected_latest_completed_candle(symbol, timeframe, now)
        result = self._scan_refresh.get((symbol, timeframe), "NOT_NEEDED")
        if result == "SUCCESS" and latest is not None and expected is not None and latest < expected:
            # A successful HTTP/download is not a successful freshness repair.
            # Yahoo can return a valid but still delayed cash-index payload;
            # report that truth instead of claiming the stale refresh worked.
            result = "STALE_AFTER_REFRESH"
        evaluation = evaluate_freshness(
            latest, expected, freshness_limit_seconds, market_open, result,
            self._scan_cache_used.get((symbol, timeframe), False), now=now,
            candle_duration_seconds=self.SECONDS[timeframe],
        )
        return {
            **evaluation.metadata(),
            "authoritative_data_fresh": evaluation.data_fresh,
            "effective_provider": "yfinance",
            "source": ("YAHOO_COMPLETE_M5_RESAMPLED_H1" if timeframe==Timeframe.H1
                       and symbol in getattr(self,"_hourly_m5_origins",()) else "YAHOO_CACHED_OR_NATIVE"),
            "refresh_attempted": result not in {"NOT_NEEDED", "SKIPPED_CIRCUIT"},
        }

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
        # Five calendar days can contain too few completed futures bars after
        # weekend/session gaps.  A bounded 10-day window gives BZ=F (and the
        # other commodity proxies) enough real M5 history for the 260-row
        # analyzer minimum; it does not synthesize missing five-minute bars.
        if symbol == "BRENT" and timeframe == Timeframe.M5:
            return "10d"
        if timeframe == Timeframe.H1 and is_session_index:
            return "15mo"
        if timeframe in {Timeframe.M15, Timeframe.M5} and is_session_index:
            return "1mo"
        return self.INTERVALS[timeframe][1]

    def _download(self, ticker: str, interval: str, period: str):
        guard=getattr(self,"_split_request_guard",None)
        if callable(guard):guard(1)
        import yfinance as yf
        timeout = max(1.0, float(os.getenv("YFINANCE_HTTP_TIMEOUT_SEC", "20")))
        with _SDK_LOCK:
            _configure_sdk_cache(yf)
            return yf.download(
                ticker, interval=interval, period=period, progress=False,
                auto_adjust=False, threads=False, timeout=timeout,
            )

    def _download_batch(self, tickers: Sequence[str], interval: str, period: str):
        guard=getattr(self,"_split_request_guard",None)
        if callable(guard):guard(len(tickers))
        import yfinance as yf
        timeout = max(1.0, float(os.getenv("YFINANCE_HTTP_TIMEOUT_SEC", "20")))
        with _SDK_LOCK:
            _configure_sdk_cache(yf)
            frame = yf.download(
                list(tickers), interval=interval, period=period, progress=False,
                auto_adjust=False, threads=False, group_by="column", timeout=timeout,
            )
            self._last_batch_failures = _yfinance_transient_failures(tickers)
        return frame

    def _normalize_frame(
        self, symbol: str, timeframe: Timeframe, frame, *, required_rows: int | None = None,
        source_seconds: int | None = None,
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
        duration = timedelta(seconds=source_seconds or self.SECONDS[timeframe])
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
            rows = connection.execute(
                "SELECT fetched_at,expires_at,payload,candle_limit FROM yfinance_cache "
                "WHERE symbol=? AND timeframe=? AND candle_limit>=? "
                "ORDER BY fetched_at DESC, candle_limit DESC",
                (symbol, timeframe.value, limit),
            ).fetchall()
        minimum_valid = _minimum_valid(limit)
        for row in rows:
            try:
                fetched_at = datetime.fromisoformat(row[0])
                expires_at = datetime.fromisoformat(row[1])
                candles = tuple(
                    Candle(
                        datetime.fromisoformat(item["timestamp"]), item["open"],
                        item["high"], item["low"], item["close"], item["volume"],
                    )
                    for item in json.loads(row[2])
                )
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                continue
            if len(candles) < minimum_valid:
                continue
            if not allow_stale and _cached_dataset_requires_refresh(
                symbol, timeframe, candles, fetched_at, expires_at,
                minimum_refresh_seconds=minimum_refresh_seconds, now=now,
            ):
                continue
            self._metrics["cache_hits"] += 1
            return tuple(candles[-limit:])
        self._metrics["cache_misses"] += 1
        return None

    def cache_fetched_at(self, symbol: str, timeframe: Timeframe, limit: int) -> datetime | None:
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute(
                "SELECT fetched_at FROM yfinance_cache WHERE symbol=? AND timeframe=? "
                "AND candle_limit>=? ORDER BY fetched_at DESC, candle_limit DESC LIMIT 1",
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
        return MacroObservation(symbol, latest.close, change, latest.timestamp + timedelta(days=1), "Yahoo Finance kapanmış günlük mumları; zaman damgası mum kapanışıdır")

    def reset_scan_metrics(self) -> None:
        self._metrics = _empty_metrics()
        self._scan_refresh = {}
        self._scan_success_depth = {}
        self._scan_cache_used = {}
        self._circuit_skip_logs = set()
        self._recovery_probe_used = False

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

    def _mark_scan_success(
        self, symbol: str, timeframe: Timeframe, requested_depth: int,
    ) -> None:
        key = (symbol, timeframe)
        self._scan_refresh[key] = "SUCCESS"
        self._scan_success_depth[key] = max(
            self._scan_success_depth.get(key, 0), int(requested_depth),
        )
        self._scan_cache_used[key] = False

    def _mark_stored_scan_success(
        self, symbol: str, stored: Mapping[Timeframe, int],
    ) -> None:
        for timeframe, depth in stored.items():
            self._mark_scan_success(symbol, timeframe, depth)

    def _initialize(self) -> None:
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS yfinance_cache (
                symbol TEXT NOT NULL,timeframe TEXT NOT NULL,candle_limit INTEGER NOT NULL,
                fetched_at TEXT NOT NULL,expires_at TEXT NOT NULL,payload TEXT NOT NULL,
                PRIMARY KEY(symbol,timeframe,candle_limit))"""
            )


def resample_completed_candles(
    candles: Sequence[Candle], source_timeframe: Timeframe,
    requested_timeframe: Timeframe,
) -> tuple[Candle, ...]:
    """Safely aggregate only exact, contiguous, completed lower-TF buckets."""
    factors = {
        (Timeframe.M5, Timeframe.M15): 3,
        (Timeframe.H1, Timeframe.H4): 4,
    }
    factor = factors.get((source_timeframe, requested_timeframe))
    if factor is None:
        raise ValueError(
            f"Unsafe resample requested: {source_timeframe.value}->{requested_timeframe.value}"
        )
    source_seconds = YFinanceProvider.SECONDS[source_timeframe]
    target_seconds = YFinanceProvider.SECONDS[requested_timeframe]
    buckets: dict[datetime, list[Candle]] = {}
    for candle in sorted(candles, key=lambda item: item.timestamp):
        timestamp = candle.timestamp.astimezone(UTC)
        boundary = datetime.fromtimestamp(
            (int(timestamp.timestamp()) // target_seconds) * target_seconds, UTC,
        )
        buckets.setdefault(boundary, []).append(candle)
    result: list[Candle] = []
    for boundary in sorted(buckets):
        group = sorted(buckets[boundary], key=lambda item: item.timestamp)
        actual = tuple(item.timestamp.astimezone(UTC) for item in group)
        expected = tuple(
            actual[0] + timedelta(seconds=source_seconds * offset)
            for offset in range(factor)
        ) if actual else ()
        if actual != expected:
            continue
        result.append(Candle(
            boundary, group[0].open, max(item.high for item in group),
            min(item.low for item in group), group[-1].close,
            sum(item.volume or 0 for item in group),
        ))
    return tuple(result)


def _aggregate(candles: Sequence[Candle], timeframe: Timeframe, size: int) -> tuple[Candle, ...]:
    if timeframe != Timeframe.H4 or size != 4:
        raise ValueError("Yahoo aggregation only supports contiguous H1->H4 buckets.")
    return resample_completed_candles(candles, Timeframe.H1, Timeframe.H4)


def _minimum_valid(limit: int) -> int:
    return min(limit, 260) if limit >= 200 else max(1, min(limit, 2))


def _cached_dataset_requires_refresh(
    symbol: str, timeframe: Timeframe, candles: Sequence[Candle],
    fetched_at: datetime, expires_at: datetime, *,
    minimum_refresh_seconds: int | None, now: datetime,
) -> bool:
    if not candles:
        return True
    expected = _expected_latest_completed_candle(symbol, timeframe, now)
    if expected is not None:
        return candles[-1].timestamp < expected
    # During a known closed session no new completed candle is expected.
    if not _yahoo_market_is_open(symbol, now):
        return False
    return expires_at <= now and (
        minimum_refresh_seconds is None
        or now - fetched_at >= timedelta(seconds=minimum_refresh_seconds)
    )


def _expected_latest_completed_candle(
    symbol: str, timeframe: Timeframe, now: datetime,
) -> datetime | None:
    now = now.astimezone(UTC)
    if not _yahoo_market_is_open(symbol, now):
        return None
    if timeframe == Timeframe.WEEKLY:
        current_week = (now - timedelta(days=now.weekday())).replace(
            hour=0, minute=0, second=0, microsecond=0,
        )
        return current_week - timedelta(days=7)
    if timeframe == Timeframe.DAILY:
        candidate = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        if (YFINANCE_SYMBOLS.get(symbol) or YFINANCE_COMMODITY_PROXIES.get(symbol)) not in {"BTC-USD", "ETH-USD"}:
            while candidate.weekday() >= 5:
                candidate -= timedelta(days=1)
        return candidate
    seconds = YFinanceProvider.SECONDS[timeframe]
    boundary = (int(now.timestamp()) // seconds) * seconds
    return datetime.fromtimestamp(boundary - seconds, tz=UTC)


def _yahoo_market_is_open(symbol: str, now: datetime) -> bool:
    ticker = YFINANCE_SYMBOLS.get(symbol) or YFINANCE_COMMODITY_PROXIES.get(symbol, "")
    weekday = now.weekday()
    minute = now.hour * 60 + now.minute
    if ticker in {"BTC-USD", "ETH-USD"}:
        return True
    if ticker.endswith("=X"):
        return (
            weekday < 4 or weekday == 4 and minute < 22 * 60
            or weekday == 6 and minute >= 22 * 60
        )
    if ticker.startswith("^"):
        if weekday >= 5:
            return False
        windows = {
            "^DJI": (13 * 60, 22 * 60), "^NDX": (13 * 60, 22 * 60),
            "^GSPC": (13 * 60, 22 * 60), "^TNX": (13 * 60, 22 * 60),
            "^VIX": (13 * 60, 22 * 60),
            "^GDAXI": (7 * 60, 17 * 60), "^FTSE": (7 * 60, 17 * 60),
            "^FCHI": (7 * 60, 17 * 60), "^STOXX50E": (7 * 60, 17 * 60),
            "^N225": (0, 7 * 60), "^AXJO": (0, 7 * 60), "^HSI": (1 * 60, 9 * 60),
        }
        start, end = windows.get(ticker, (0, 24 * 60))
        return start <= minute < end
    if ticker.endswith("=F") or ticker == "DX-Y.NYB":
        return weekday < 5
    return weekday < 5


def _empty_metrics() -> dict[str, int | float]:
    return {
        "cache_hits": 0, "cache_misses": 0, "downloads": 0, "batches": 0,
        "batch_size": max(1, int(os.getenv("YFINANCE_BATCH_SIZE", "8"))),
        "max_workers": 1,
        "max_batch_tickers": 0,
        "raw_rows": 0, "market_missing_removed": 0, "invalid_dropped": 0,
        "repaired": 0, "cleaned_valid_rows": 0, "rows_cached": 0, "max_rows_cached": 0,
        "rows_passed_to_analyzer": 0, "max_rows_per_analyzer_series": 0,
        "circuit_skips": 0,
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


def _is_yahoo_rate_limit_error(error: object) -> bool:
    text = f"{type(error).__name__} {error}".lower()
    return any(token in text for token in (
        "yfratelimiterror", "too many requests", "rate limited", "rate limit", "429",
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


