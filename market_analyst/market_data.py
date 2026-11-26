"""Provider-independent, closed-candle market data contract for V2.

This module does not call an API.  Provider adapters will later implement the
HistoricalDataProvider protocol and pass their raw responses through the
normalizer below.  Keeping this boundary strict prevents live/incomplete
candles from leaking into a historical analysis decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Iterable, Mapping, Protocol, Sequence
import logging
import os
import time
import json
import sqlite3
import threading
from contextlib import closing
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .models import Candle, Timeframe
from .request_budget import BudgetSnapshot, RequestBudget, RequestBudgetExhausted


class MarketDataError(ValueError):
    """Raised when a provider response cannot become trustworthy V2 data."""


class MarketDataUnavailable(MarketDataError):
    """A provider cannot supply a complete trustworthy snapshot."""


class TwelveDataUnavailable(MarketDataUnavailable):
    """Raised when a complete, trustworthy TwelveData snapshot is unavailable."""


class TwelveDataRateLimited(TwelveDataUnavailable):
    """Raised after TwelveData rate-limit retries have been exhausted."""


class TwelveDataBudgetExhausted(TwelveDataUnavailable):
    """Raised before HTTP when the persistent daily budget is unavailable."""


@dataclass(frozen=True)
class FreshnessEvaluation:
    """One decision/telemetry truth for closed-candle freshness."""

    data_fresh: bool
    latest_completed_candle: datetime | None
    expected_latest_completed_candle: datetime | None
    candle_age_seconds: float | None
    freshness_limit_seconds: int | None
    market_open: bool | None
    cache_used: bool
    refresh_result: str
    reason: str

    def metadata(self) -> dict[str, object]:
        return {
            "data_fresh": self.data_fresh,
            "latest_candle_timestamp": self.latest_completed_candle,
            "expected_latest_completed_candle": self.expected_latest_completed_candle,
            "candle_age_seconds": self.candle_age_seconds,
            "freshness_limit_seconds": self.freshness_limit_seconds,
            "market_open": self.market_open,
            "cache_used": self.cache_used,
            "refresh_result": self.refresh_result,
            "freshness_reason": self.reason,
        }


def evaluate_freshness(
    latest_completed_candle: datetime | None,
    expected_latest_completed_candle: datetime | None,
    freshness_limit_seconds: int | None,
    market_open: bool | None,
    refresh_result: str = "NOT_NEEDED",
    cache_used: bool = False,
    *,
    now: datetime | None = None,
    require_expected_match: bool = False,
    candle_duration_seconds: int | None = None,
) -> FreshnessEvaluation:
    """Evaluate the exact candle data used by both execution and telemetry.

    Candle timestamps identify the candle *open*. Most native-provider paths
    intentionally retain the historical open-age convention for compatibility.
    Resampled series may opt into close-age accounting so a completed M15 bar
    opened 33 minutes ago is not falsely treated as older than a 30-minute
    freshness window when it actually closed only 18 minutes ago.
    """

    now = (now or datetime.now(UTC)).astimezone(UTC)
    result = str(refresh_result or "NOT_NEEDED").upper()
    limit = None if freshness_limit_seconds is None else max(0, int(freshness_limit_seconds))
    if latest_completed_candle is None:
        return FreshnessEvaluation(
            False, None, expected_latest_completed_candle, None, limit,
            market_open, bool(cache_used), result, "LATEST_CANDLE_MISSING",
        )
    latest = latest_completed_candle.astimezone(UTC)
    expected = (
        expected_latest_completed_candle.astimezone(UTC)
        if expected_latest_completed_candle is not None else None
    )
    duration = max(0, int(candle_duration_seconds or 0))
    completed_at = latest + timedelta(seconds=duration)
    age = max(0.0, (now - completed_at).total_seconds())

    # A closed session does not create a newer expected candle. Its last valid
    # completed candle remains usable regardless of wall-clock weekend age.
    if market_open is False:
        return FreshnessEvaluation(
            True, latest, expected, age, limit, market_open,
            bool(cache_used), result, "MARKET_CLOSED_LAST_COMPLETED_VALID",
        )

    if expected is not None and latest < expected:
        expected_gap = (expected - latest).total_seconds()
        if require_expected_match:
            return FreshnessEvaluation(
                False, latest, expected, age, limit, market_open,
                bool(cache_used), result, "MISSING_EXPECTED_COMPLETED_M5",
            )
        failed_refresh = result in {
            "UNAVAILABLE", "RATE_LIMITED", "FAILED", "SKIPPED_CIRCUIT",
            "PRE_ANALYSIS_REFRESH_FAILED",
        }
        if cache_used and failed_refresh:
            return FreshnessEvaluation(
                False, latest, expected, age, limit, market_open,
                bool(cache_used), result, "EXPECTED_CANDLE_REFRESH_FAILED",
            )
        if limit is None or expected_gap > limit:
            return FreshnessEvaluation(
                False, latest, expected, age, limit, market_open,
                bool(cache_used), result, "EXPECTED_COMPLETED_CANDLE_MISSING",
            )
    if limit is not None and age > limit:
        return FreshnessEvaluation(
            False, latest, expected, age, limit, market_open,
            bool(cache_used), result, "CANDLE_AGE_LIMIT_EXCEEDED",
        )
    return FreshnessEvaluation(
        True, latest, expected, age, limit, market_open,
        bool(cache_used), result, "FRESH",
    )


class HistoricalDataProvider(Protocol):
    """Interface which every future live or historical provider must implement."""

    def get_completed_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        limit: int,
    ) -> Sequence[Candle]:
        """Return ascending, completed candles only; never include a live candle."""


class TwelveDataV2Provider:
    """Serialized, retrying TwelveData provider with persistent candle caching."""

    BASE_URL = "https://api.twelvedata.com"
    INTERVALS = {
        Timeframe.WEEKLY: "1week", Timeframe.DAILY: "1day", Timeframe.H4: "4h",
        Timeframe.H1: "1h", Timeframe.M15: "15min", Timeframe.M5: "5min",
    }
    DAILY_RESAMPLED_WEEKLY_SYMBOLS = frozenset({"XAG/USD", "XBR/USD"})

    _request_lock = threading.Lock()
    _state_lock = threading.Lock()
    _next_request_at = 0.0
    _cooldown_until = 0.0

    _TTL_ENV = {
        Timeframe.WEEKLY: ("TWELVEDATA_CACHE_TTL_WEEKLY_SEC", 604800),
        Timeframe.DAILY: ("TWELVEDATA_CACHE_TTL_DAILY_SEC", 86400),
        Timeframe.H4: ("TWELVEDATA_CACHE_TTL_4H_SEC", 14400),
        Timeframe.H1: ("TWELVEDATA_CACHE_TTL_1H_SEC", 3600),
        Timeframe.M15: ("TWELVEDATA_CACHE_TTL_15M_SEC", 900),
        Timeframe.M5: ("TWELVEDATA_CACHE_TTL_5M_SEC", 300),
    }

    def __init__(self, api_key: str | None = None, *, timeout: int | None = None, cache_path: str | Path | None = None) -> None:
        self.api_key = api_key or os.getenv("TWELVE_KEY", "").strip() or os.getenv("TWELVEDATA_API_KEY", "").strip()
        self.timeout = max(1, int(timeout if timeout is not None else os.getenv("TWELVEDATA_HTTP_TIMEOUT_SEC", "20")))
        self.request_delay = max(0.0, float(os.getenv("TWELVEDATA_REQUEST_DELAY_SEC", "10")))
        self.max_retries = max(0, int(os.getenv("TWELVEDATA_MAX_RETRIES", "3")))
        self.rate_limit_retries = max(0, int(os.getenv("TWELVEDATA_429_MAX_RETRIES", "1")))
        self.backoff_base = max(0.0, float(os.getenv("TWELVEDATA_BACKOFF_BASE_SEC", "2")))
        self.provider_cooldown = max(0.0, float(os.getenv("TWELVEDATA_PROVIDER_COOLDOWN_SEC", "60")))
        self.route_circuit_seconds = max(1, int(os.getenv("TWELVEDATA_ROUTE_CIRCUIT_SEC", "900")))
        self.cache_grace = max(0, int(os.getenv("TWELVEDATA_CACHE_GRACE_SEC", "20")))
        state_dir = Path(os.getenv("V2_STATE_DIR", "."))
        self.cache_path = Path(cache_path) if cache_path is not None else state_dir / "twelvedata_cache.sqlite3"
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._cache: dict[tuple[str, Timeframe, int], tuple[datetime, tuple[Candle, ...]]] = {}
        self.budget = RequestBudget(self.cache_path)
        self._metrics = {"cache_hits": 0, "cache_misses": 0, "http_requests": 0, "429_count": 0}
        self._circuit_logs: set[tuple[str, str, str]] = set()
        self._plan_restriction_logs: set[tuple[str, str]] = set()
        self._initialize_cache()
        self._unusable_routes = self._load_unusable_routes()
        self._plan_restrictions = self._load_plan_restrictions()

    def get_completed_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        limit: int,
        *,
        minimum_refresh_seconds: int | None = None,
        force_refresh: bool = False,
    ) -> Sequence[Candle]:
        key = (symbol, timeframe, limit)
        cached = None if force_refresh else self._read_cache(
            key, minimum_refresh_seconds=minimum_refresh_seconds,
        )
        if cached is not None:
            if self._cooldown_remaining() > 0:
                LOG.info("TD_CACHE_FALLBACK | symbol=%s | timeframe=%s", symbol, timeframe.value)
            return cached
        if not self.api_key:
            raise TwelveDataUnavailable("TWELVE_KEY is required by the V2 market data provider.")
        self._reject_plan_restriction(symbol, timeframe.value)
        route = (symbol, timeframe.value)
        circuit = self._active_route_circuit(symbol, timeframe)
        if circuit is not None:
            reason, expires_at = circuit
            if reason == "PLAN_RESTRICTION":
                self._open_plan_restriction(symbol)
                self._reject_plan_restriction(symbol, timeframe.value)
            log_key = (symbol, timeframe.value, expires_at.isoformat())
            if log_key not in self._circuit_logs:
                self._circuit_logs.add(log_key)
                LOG.warning(
                    "TD_CIRCUIT_OPEN | symbol=%s | timeframe=%s | reason=%s | expires_at=%s",
                    symbol, timeframe.value, reason, expires_at.isoformat(),
                )
            raise TwelveDataUnavailable(
                f"TWELVEDATA_CIRCUIT_OPEN | symbol={symbol} | timeframe={timeframe.value} | reason={reason}"
            )
        if route in self._unusable_routes:
            raise TwelveDataUnavailable(
                f"TWELVEDATA_ROUTE_CONFIRMED_UNUSABLE | symbol={symbol} | timeframe={timeframe.value}"
            )
        try:
            if timeframe == Timeframe.WEEKLY and symbol in self.DAILY_RESAMPLED_WEEKLY_SYMBOLS:
                candles = self._daily_resampled_weekly(symbol, limit)
            else:
                payload = self._get("time_series", {
                    "symbol": symbol, "interval": self.INTERVALS[timeframe],
                    "outputsize": limit + 1, "apikey": self.api_key,
                    "format": "JSON", "timezone": "UTC",
                })
                values = payload.get("values")
                if not isinstance(values, list) or len(values) < 2:
                    raise TwelveDataUnavailable(_twelvedata_payload_error(payload, symbol, self.INTERVALS[timeframe]))
                candles = _completed_twelvedata_candles(
                    values, symbol=symbol, timeframe=timeframe, limit=limit,
                    # Intraday output is explicitly requested in UTC.  Daily
                    # and weekly values are provider trading dates and remain
                    # UTC calendar boundaries for the V2 candle contract.
                    timezone_name="UTC", now=datetime.now(UTC),
                )
        except TwelveDataRateLimited:
            self._open_route_circuit(symbol, timeframe, "RATE_LIMITED")
            fallback = self._read_cache(key, allow_stale=True)
            if fallback is not None:
                LOG.info("TD_CACHE_FALLBACK | symbol=%s | timeframe=%s", symbol, timeframe.value)
                return fallback
            LOG.warning("TD_UNAVAILABLE | symbol=%s | reason=RATE_LIMITED", symbol)
            raise
        except TwelveDataUnavailable as exc:
            if _permanent_twelvedata_failure(str(exc)):
                failure_code = _twelvedata_failure_code(str(exc))
                if failure_code == "PLAN_RESTRICTION":
                    self._open_plan_restriction(symbol)
                else:
                    self._open_route_circuit(symbol, timeframe, failure_code)
                    self._mark_unusable_route(symbol, timeframe, str(exc))
            raise
        self._write_cache(key, candles)
        return candles

    def _daily_resampled_weekly(self, symbol: str, limit: int) -> tuple[Candle, ...]:
        daily_output = max(limit * 8 + 15, limit + 2)
        payload = self._get("time_series", {
            "symbol": symbol, "interval": self.INTERVALS[Timeframe.DAILY],
            "outputsize": daily_output, "apikey": self.api_key, "format": "JSON",
            "timezone": "UTC",
        })
        values = payload.get("values")
        if not isinstance(values, list) or len(values) < 2:
            raise TwelveDataUnavailable(
                _twelvedata_payload_error(payload, symbol, self.INTERVALS[Timeframe.DAILY], weekly_fallback=True)
            )
        now = datetime.now(UTC)
        daily = _completed_twelvedata_candles(
            values, symbol=symbol, timeframe=Timeframe.DAILY,
            limit=daily_output, timezone_name="UTC", now=now,
        )
        weekly = _resample_completed_weeks(daily, now)
        if len(weekly) < limit:
            raise TwelveDataUnavailable(
                f"INSUFFICIENT_DAILY_FOR_WEEKLY_RESAMPLE | symbol={symbol} | daily={len(daily)} | weekly={len(weekly)} | required={limit}"
            )
        return weekly[-limit:]

    def execution_quality(self, snapshot: "MultiTimeframeData", *, allow_http: bool = True, provider_symbol: str | None = None):
        from .decision import ExecutionQuality
        now = datetime.now(UTC)
        ages = [(now - series.latest.timestamp).total_seconds() for series in snapshot.series.values()]
        fresh = bool(ages) and min(ages) <= 3600
        coverage = len(snapshot.series) / len(self.INTERVALS)
        notes = [] if fresh else ["En son kapanmÄ±ÅŸ mum bir saatten daha eski."]
        spread_ok = None
        spread_score = 0
        midpoint = bid = ask = spread_bps = None
        try:
            quote = self._cached_quote(provider_symbol or snapshot.symbol, purpose="execution", allow_http=allow_http)
            bid, ask = float(quote["bid"]), float(quote["ask"])
            midpoint = (bid + ask) / 2
            spread_bps = ((ask - bid) / midpoint * 10_000) if midpoint else float("inf")
            maximum = float(os.getenv("MAX_SPREAD_BPS", "8"))
            spread_ok = 0 <= spread_bps <= maximum
            spread_score = max(0, round(20 * (1 - min(spread_bps, maximum) / maximum))) if maximum else 0
            if not spread_ok:
                notes.append(f"GÃ¼ncel spread {spread_bps:.2f} bps ve {maximum:.2f} bps sÄ±nÄ±rÄ±nÄ± aÅŸÄ±yor.")
        except Exception as exc:
            notes.append(f"GÃ¼ncel bid/ask verisi mevcut deÄŸil: {exc}")
        score = round(30 + coverage * 35 + (15 if fresh else 0) + spread_score)
        return ExecutionQuality(
            min(100, score), spread_ok, fresh, tuple(notes), midpoint,
            "CanlÄ± bid/ask orta fiyatÄ±" if midpoint is not None else None,
            bid, ask, spread_bps,
        )

    def macro_observation(self, symbol: str):
        from .news_macro import MacroObservation
        provider_symbol = os.getenv(f"MACRO_SYMBOL_{symbol}", symbol)
        item = self._cached_quote(provider_symbol, purpose="macro")
        value = float(item["close"])
        previous = float(item["previous_close"])
        change = ((value - previous) / previous * 100) if previous else 0.0
        return MacroObservation(symbol, value, change, datetime.now(UTC), "Twelve Data quote")

    def _get(self, endpoint: str, params: Mapping[str, object]) -> Mapping[str, object]:
        request = Request(f"{self.BASE_URL}/{endpoint}?{urlencode(params)}", headers={"User-Agent": "ForexAIAnalyst/2.0"})
        with self.__class__._request_lock:
            self._reject_during_cooldown()
            allowed_rate_limit_retries = min(self.max_retries, self.rate_limit_retries)
            for retry in range(self.max_retries + 1):
                self._wait_for_request_slot()
                try:
                    try:
                        self.budget.consume(reserved=retry > 0)
                    except RequestBudgetExhausted as exc:
                        raise TwelveDataBudgetExhausted(str(exc)) from None
                    self._metrics["http_requests"] += 1
                    payload = self._perform_http_request(request)
                    self._set_next_request_time()
                    self._clear_global_cooldown()
                    if not isinstance(payload, Mapping):
                        raise TwelveDataUnavailable(f"Unexpected Twelve Data response for {endpoint}.")
                    return payload
                except HTTPError as exc:
                    self._set_next_request_time()
                    if exc.code == 404:
                        detail = _http_error_message(exc)
                        raise TwelveDataUnavailable(
                            f"{_classify_twelvedata_error(detail, status=404)} | "
                            f"endpoint={endpoint} | symbol={params.get('symbol', 'unknown')} | "
                            f"interval={params.get('interval', 'n/a')} | status=404 | detail={detail}"
                        ) from None
                    if exc.code != 429:
                        raise
                    self._metrics["429_count"] += 1
                    wait = self._retry_wait(exc, retry)
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    if retry < allowed_rate_limit_retries:
                        LOG.warning(
                            "TD_RATE_LIMIT | symbol=%s | endpoint=%s | retry=%s | "
                            "retry_after=%s | wait_seconds=%.2f | cooldown_seconds=%.2f",
                            params.get("symbol", "unknown"), endpoint, retry + 1,
                            retry_after or "none", wait, wait,
                        )
                        self._set_global_cooldown(wait)
                        self._sleep("TWELVEDATA_RETRY_BACKOFF", wait)
                        self._clear_elapsed_cooldown()
                        continue
                    cooldown = max(wait, self.provider_cooldown)
                    self._set_global_cooldown(cooldown)
                    LOG.warning(
                        "TD_RATE_LIMIT | symbol=%s | endpoint=%s | retry=%s | "
                        "retry_after=%s | wait_seconds=%.2f | cooldown_seconds=%.2f",
                        params.get("symbol", "unknown"), endpoint, retry + 1,
                        retry_after or "none", wait, cooldown,
                    )
                    raise TwelveDataRateLimited(f"TwelveData rate limit; provider cooling down for {cooldown:.2f}s") from None
        raise TwelveDataUnavailable(f"TwelveData request failed for {endpoint}.")

    def _perform_http_request(self, request: Request) -> Mapping[str, object]:
        with urlopen(request, timeout=self.timeout) as response:
            return json.loads(response.read())

    def _reject_during_cooldown(self) -> None:
        remaining = self._cooldown_remaining()
        if remaining > 0:
            raise TwelveDataRateLimited(f"TwelveData provider cooldown active for {remaining:.2f}s")

    def _wait_for_request_slot(self) -> None:
        with self.__class__._state_lock:
            wait = max(0.0, self.__class__._next_request_at - time.monotonic())
        if wait:
            self._sleep("TWELVEDATA_REQUEST_PACING", wait)

    @staticmethod
    def _sleep(reason: str, seconds: float) -> None:
        LOG.info("SLEEP | reason=%s | seconds=%.2f", reason, seconds)
        time.sleep(seconds)

    def _set_next_request_time(self) -> None:
        with self.__class__._state_lock:
            self.__class__._next_request_at = time.monotonic() + self.request_delay

    def _set_global_cooldown(self, seconds: float) -> None:
        with self.__class__._state_lock:
            self.__class__._cooldown_until = max(self.__class__._cooldown_until, time.monotonic() + seconds)

    def _clear_elapsed_cooldown(self) -> None:
        with self.__class__._state_lock:
            if self.__class__._cooldown_until <= time.monotonic():
                self.__class__._cooldown_until = 0.0

    def _clear_global_cooldown(self) -> None:
        with self.__class__._state_lock:
            self.__class__._cooldown_until = 0.0

    def _cooldown_remaining(self) -> float:
        with self.__class__._state_lock:
            return max(0.0, self.__class__._cooldown_until - time.monotonic())

    def _retry_wait(self, exc: HTTPError, retry: int) -> float:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        if retry_after:
            try:
                return max(0.0, float(retry_after))
            except ValueError:
                try:
                    parsed = parsedate_to_datetime(retry_after)
                    return max(0.0, (parsed.astimezone(UTC) - datetime.now(UTC)).total_seconds())
                except (TypeError, ValueError):
                    pass
        return self.backoff_base * (2 ** retry)

    def _initialize_cache(self) -> None:
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS candle_cache (
                symbol TEXT NOT NULL, timeframe TEXT NOT NULL, candle_limit INTEGER NOT NULL,
                fetched_at TEXT, expires_at TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(symbol, timeframe, candle_limit))"""
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(candle_cache)")}
            if "fetched_at" not in columns:
                connection.execute("ALTER TABLE candle_cache ADD COLUMN fetched_at TEXT")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS quote_cache (
                symbol TEXT NOT NULL, purpose TEXT NOT NULL, expires_at TEXT NOT NULL,
                payload TEXT NOT NULL, PRIMARY KEY(symbol,purpose))"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS unusable_routes (
                symbol TEXT NOT NULL,timeframe TEXT NOT NULL,reason TEXT NOT NULL,
                confirmed_at TEXT NOT NULL,PRIMARY KEY(symbol,timeframe))"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS provider_route_circuits (
                provider TEXT NOT NULL,symbol TEXT NOT NULL,timeframe TEXT NOT NULL,
                reason TEXT NOT NULL,expires_at TEXT NOT NULL,
                PRIMARY KEY(provider,symbol,timeframe))"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS provider_symbol_restrictions (
                provider TEXT NOT NULL,symbol TEXT NOT NULL,reason TEXT NOT NULL,
                opened_at TEXT NOT NULL,PRIMARY KEY(provider,symbol))"""
            )

    def _load_unusable_routes(self) -> set[tuple[str, str]]:
        with closing(sqlite3.connect(self.cache_path)) as connection:
            return {(row[0], row[1]) for row in connection.execute(
                "SELECT symbol,timeframe FROM unusable_routes"
            ).fetchall()}

    def _load_plan_restrictions(self) -> dict[str, str]:
        with closing(sqlite3.connect(self.cache_path)) as connection:
            restrictions = {
                str(row[0]): str(row[1]) for row in connection.execute(
                    """SELECT symbol,reason FROM provider_symbol_restrictions
                    WHERE provider=?""", ("twelvedata",),
                ).fetchall()
            }
            # Upgrade prior timeframe-level records without another provider call.
            for symbol, _reason in connection.execute(
                """SELECT DISTINCT symbol,reason FROM unusable_routes
                WHERE reason LIKE '%TWELVEDATA_PLAN_RESTRICTION%'"""
            ).fetchall():
                restrictions.setdefault(str(symbol), "PLAN_RESTRICTION")
        return restrictions

    def _open_plan_restriction(self, symbol: str) -> None:
        if symbol in self._plan_restrictions:
            return
        reason = "PLAN_RESTRICTION"
        self._plan_restrictions[symbol] = reason
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """INSERT INTO provider_symbol_restrictions
                (provider,symbol,reason,opened_at) VALUES(?,?,?,?)
                ON CONFLICT(provider,symbol) DO UPDATE SET
                reason=excluded.reason,opened_at=excluded.opened_at""",
                ("twelvedata", symbol, reason, datetime.now(UTC).isoformat()),
            )
        LOG.warning("TD_PLAN_RESTRICTION_OPEN | symbol=%s", symbol)

    def _reject_plan_restriction(self, symbol: str, timeframe: str) -> None:
        reason = self._plan_restrictions.get(symbol)
        if reason is None:
            return
        log_key = (symbol, timeframe)
        if log_key not in self._plan_restriction_logs:
            self._plan_restriction_logs.add(log_key)
            LOG.warning(
                "TD_PLAN_RESTRICTION_SKIP | symbol=%s | timeframe=%s",
                symbol, timeframe,
            )
        raise TwelveDataUnavailable(
            f"TWELVEDATA_PLAN_RESTRICTION_ACTIVE | symbol={symbol} | timeframe={timeframe}"
        )

    def plan_restriction_active(self, symbol: str) -> bool:
        """Return known plan state without an HTTP request or pacing delay."""
        return symbol in self._plan_restrictions

    def log_plan_restriction_skip(self, symbol: str, timeframe: str) -> None:
        """Emit the existing skip diagnostic without entering the HTTP path."""
        if symbol not in self._plan_restrictions:
            return
        log_key = (symbol, timeframe)
        if log_key not in self._plan_restriction_logs:
            self._plan_restriction_logs.add(log_key)
            LOG.warning(
                "TD_PLAN_RESTRICTION_SKIP | symbol=%s | timeframe=%s",
                symbol, timeframe,
            )

    def _mark_unusable_route(self, symbol: str, timeframe: Timeframe, reason: str) -> None:
        self._unusable_routes.add((symbol, timeframe.value))
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """INSERT INTO unusable_routes(symbol,timeframe,reason,confirmed_at)
                VALUES(?,?,?,?) ON CONFLICT(symbol,timeframe) DO UPDATE SET
                reason=excluded.reason,confirmed_at=excluded.confirmed_at""",
                (symbol, timeframe.value, reason, datetime.now(UTC).isoformat()),
            )

    def _open_route_circuit(self, symbol: str, timeframe: Timeframe, reason: str) -> None:
        expires_at = datetime.now(UTC) + timedelta(seconds=self.route_circuit_seconds)
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """INSERT INTO provider_route_circuits
                (provider,symbol,timeframe,reason,expires_at) VALUES(?,?,?,?,?)
                ON CONFLICT(provider,symbol,timeframe) DO UPDATE SET
                reason=excluded.reason,expires_at=excluded.expires_at""",
                ("twelvedata", symbol, timeframe.value, reason, expires_at.isoformat()),
            )
        LOG.warning(
            "TD_CIRCUIT_OPENED | symbol=%s | timeframe=%s | reason=%s | cooldown_seconds=%s",
            symbol, timeframe.value, reason, self.route_circuit_seconds,
        )

    def _active_route_circuit(
        self, symbol: str, timeframe: Timeframe,
    ) -> tuple[str, datetime] | None:
        now = datetime.now(UTC)
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            row = connection.execute(
                """SELECT reason,expires_at FROM provider_route_circuits
                WHERE provider=? AND symbol=? AND timeframe=?""",
                ("twelvedata", symbol, timeframe.value),
            ).fetchone()
            if not row:
                return None
            expires_at = datetime.fromisoformat(row[1])
            if expires_at <= now:
                connection.execute(
                    """DELETE FROM provider_route_circuits
                    WHERE provider=? AND symbol=? AND timeframe=?""",
                    ("twelvedata", symbol, timeframe.value),
                )
                return None
        return str(row[0]), expires_at

    def _read_cache(self, key: tuple[str, Timeframe, int], *, minimum_refresh_seconds: int | None = None, allow_stale: bool = False) -> tuple[Candle, ...] | None:
        now = datetime.now(UTC)
        memory = self._cache.get(key)
        if memory and memory[0] > now:
            self._metrics["cache_hits"] += 1
            return memory[1]
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute(
                "SELECT fetched_at, expires_at, payload FROM candle_cache WHERE symbol=? AND timeframe=? AND candle_limit=?",
                (key[0], key[1].value, key[2]),
            ).fetchone()
        if not row:
            self._metrics["cache_misses"] += 1
            return None
        fetched_at = datetime.fromisoformat(row[0]) if row[0] else datetime.min.replace(tzinfo=UTC)
        expires_at = datetime.fromisoformat(row[1])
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
        if expires_at > now:
            self._cache[key] = (expires_at, candles)
        return candles

    def _write_cache(self, key: tuple[str, Timeframe, int], candles: tuple[Candle, ...]) -> None:
        expires_at = self._cache_expiry(key[1], datetime.now(UTC))
        fetched_at = datetime.now(UTC)
        payload = json.dumps([{"timestamp": item.timestamp.isoformat(), "open": item.open, "high": item.high, "low": item.low, "close": item.close, "volume": item.volume} for item in candles])
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """INSERT INTO candle_cache(symbol,timeframe,candle_limit,fetched_at,expires_at,payload)
                VALUES(?,?,?,?,?,?) ON CONFLICT(symbol,timeframe,candle_limit)
                DO UPDATE SET fetched_at=excluded.fetched_at,expires_at=excluded.expires_at,payload=excluded.payload""",
                (key[0], key[1].value, key[2], fetched_at.isoformat(), expires_at.isoformat(), payload),
            )
        self._cache[key] = (expires_at, candles)

    def _cache_expiry(self, timeframe: Timeframe, now: datetime) -> datetime:
        env_name, default_ttl = self._TTL_ENV[timeframe]
        maximum = now + timedelta(seconds=max(1, int(os.getenv(env_name, str(default_ttl)))))
        seconds = {Timeframe.WEEKLY: 604800, Timeframe.DAILY: 86400, Timeframe.H4: 14400, Timeframe.H1: 3600, Timeframe.M15: 900, Timeframe.M5: 300}[timeframe]
        epoch = int(now.timestamp())
        next_boundary = datetime.fromtimestamp(((epoch // seconds) + 1) * seconds, UTC) + timedelta(seconds=self.cache_grace)
        return min(maximum, next_boundary)

    def cached_candles(self, symbol: str, timeframe: Timeframe, limit: int, *, allow_stale: bool = True) -> tuple[Candle, ...] | None:
        """Read persistent cache without ever issuing HTTP."""
        return self._read_cache((symbol, timeframe, limit), allow_stale=allow_stale)

    def cache_fetched_at(self, symbol: str, timeframe: Timeframe, limit: int) -> datetime | None:
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute(
                "SELECT fetched_at FROM candle_cache WHERE symbol=? AND timeframe=? AND candle_limit=?",
                (symbol, timeframe.value, limit),
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] else None

    def claim_refresh_slot(self, key: str, interval_seconds: int) -> bool:
        return self.budget.claim_interval(key, interval_seconds)

    def reset_scan_metrics(self) -> None:
        self._metrics = {"cache_hits": 0, "cache_misses": 0, "http_requests": 0, "429_count": 0}

    def scan_metrics(self) -> Mapping[str, int]:
        return dict(self._metrics)

    def budget_snapshot(self) -> BudgetSnapshot:
        return self.budget.snapshot()

    def _cached_quote(self, symbol: str, *, purpose: str, allow_http: bool = True) -> Mapping[str, object]:
        ttl_name = "TWELVEDATA_MACRO_CACHE_SEC" if purpose == "macro" else "TWELVEDATA_QUOTE_CACHE_SEC"
        ttl_default = "7200" if purpose == "macro" else "3600"
        now = datetime.now(UTC)
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute("SELECT expires_at,payload FROM quote_cache WHERE symbol=? AND purpose=?", (symbol, purpose)).fetchone()
        if row and datetime.fromisoformat(row[0]) > now:
            self._metrics["cache_hits"] += 1
            if self._cooldown_remaining() > 0:
                LOG.info("TD_CACHE_FALLBACK | symbol=%s | timeframe=quote", symbol)
            return json.loads(row[1])
        self._metrics["cache_misses"] += 1
        if not allow_http:
            raise TwelveDataUnavailable("GÃ¼ncel execution quote cache kaydÄ± mevcut deÄŸil.")
        self._reject_plan_restriction(symbol, "quote")
        if not self.api_key:
            raise TwelveDataUnavailable("TWELVE_KEY is required by the V2 market data provider.")
        try:
            payload = self._get("quote", {"symbol": symbol, "apikey": self.api_key})
        except TwelveDataRateLimited:
            with closing(sqlite3.connect(self.cache_path)) as connection:
                fallback = connection.execute(
                    "SELECT expires_at,payload FROM quote_cache WHERE symbol=? AND purpose=?",
                    (symbol, purpose),
                ).fetchone()
            if fallback and datetime.fromisoformat(fallback[0]) > datetime.now(UTC):
                self._metrics["cache_hits"] += 1
                LOG.info("TD_CACHE_FALLBACK | symbol=%s | timeframe=quote", symbol)
                return json.loads(fallback[1])
            LOG.warning("TD_UNAVAILABLE | symbol=%s | reason=RATE_LIMITED", symbol)
            raise
        expires_at = now + timedelta(seconds=max(1, int(os.getenv(ttl_name, ttl_default))))
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                "INSERT INTO quote_cache(symbol,purpose,expires_at,payload) VALUES(?,?,?,?) ON CONFLICT(symbol,purpose) DO UPDATE SET expires_at=excluded.expires_at,payload=excluded.payload",
                (symbol, purpose, expires_at.isoformat(), json.dumps(payload)),
            )
        return payload

    @classmethod
    def reset_global_state_for_tests(cls) -> None:
        with cls._state_lock:
            cls._next_request_at = 0.0
            cls._cooldown_until = 0.0


LOG = logging.getLogger("market_analyst.twelvedata")


def _provider_timestamp(value: object, timezone_name: str = "UTC") -> str:
    """Convert a TwelveData wall-clock timestamp to an explicit UTC instant.

    TwelveData's default timezone differs by asset class (forex defaults to
    Australia/Sydney).  Treating an offset-less value as UTC can therefore
    move a candle into the future by many hours.  Runtime requests now ask for
    UTC explicitly, while this parser also remains correct for exchange/IANA
    timezone payloads used by diagnostics and tests.
    """

    raw = str(value).strip().replace("Z", "+00:00")
    parsed = datetime.fromisoformat(raw.replace(" ", "T"))
    if parsed.tzinfo is None:
        try:
            timezone = ZoneInfo(str(timezone_name or "UTC"))
        except (ZoneInfoNotFoundError, ValueError):
            timezone = UTC
        parsed = parsed.replace(tzinfo=timezone)
    return parsed.astimezone(UTC).isoformat()


def _completed_twelvedata_candles(
    values: Sequence[Mapping[str, object]], *, symbol: str,
    timeframe: Timeframe, limit: int, timezone_name: str,
    now: datetime,
) -> tuple[Candle, ...]:
    """Normalize one TD response and retain only candles completed by ``now``."""

    now = now.astimezone(UTC)
    rows = []
    for item in reversed(values):
        timestamp = datetime.fromisoformat(
            _provider_timestamp(item["datetime"], timezone_name),
        ).astimezone(UTC)
        if timestamp > now:
            LOG.warning(
                "FUTURE_CANDLE_REJECTED | provider=twelvedata | symbol=%s | "
                "timeframe=%s | timestamp=%s | scan_utc=%s",
                symbol, timeframe.value, timestamp.isoformat(), now.isoformat(),
            )
            continue
        if timestamp + timedelta(seconds=_timeframe_seconds(timeframe)) > now:
            # Current provider bar: valid market data, but not completed yet.
            continue
        rows.append({
            "timestamp": timestamp, "open": item["open"], "high": item["high"],
            "low": item["low"], "close": item["close"],
            "volume": item.get("volume"), "completed": True,
        })
    normalized = normalize_candles(
        rows, symbol=symbol, timeframe=timeframe, provider="twelvedata-v2",
    ).candles
    return tuple(normalized[-limit:])


def _timeframe_seconds(timeframe: Timeframe) -> int:
    return {
        Timeframe.M5: 300,
        Timeframe.M15: 900,
        Timeframe.H1: 3600,
        Timeframe.H4: 14400,
        Timeframe.DAILY: 86400,
        Timeframe.WEEKLY: 604800,
    }[timeframe]


def _resample_completed_weeks(daily: Sequence[Candle], now: datetime) -> tuple[Candle, ...]:
    """Aggregate valid daily candles into UTC Monday weeks, excluding this week."""
    current_week = (now - timedelta(days=now.weekday())).date()
    buckets: dict[datetime, list[Candle]] = {}
    for candle in daily:
        week_date = (candle.timestamp - timedelta(days=candle.timestamp.weekday())).date()
        if week_date >= current_week:
            continue
        boundary = datetime.combine(week_date, datetime.min.time(), tzinfo=UTC)
        buckets.setdefault(boundary, []).append(candle)
    result = []
    for boundary in sorted(buckets):
        group = sorted(buckets[boundary], key=lambda item: item.timestamp)
        result.append(Candle(
            boundary, group[0].open, max(item.high for item in group),
            min(item.low for item in group), group[-1].close,
            sum(item.volume or 0 for item in group),
        ))
    return tuple(result)


def _twelvedata_payload_error(
    payload: Mapping[str, object], symbol: str, interval: str, *, weekly_fallback: bool = False,
) -> str:
    message = str(payload.get("message", "empty response"))
    code = _classify_twelvedata_error(message)
    if code == "TWELVEDATA_EMPTY_DATA" and weekly_fallback:
        code = "INSUFFICIENT_DAILY_FOR_WEEKLY_RESAMPLE"
    return f"{code} | symbol={symbol} | interval={interval} | detail={message}"


def _classify_twelvedata_error(message: str, *, status: int | None = None) -> str:
    lowered = message.casefold()
    if "symbol" in lowered and any(word in lowered for word in ("not found", "invalid", "unknown")):
        return "TWELVEDATA_SYMBOL_NOT_FOUND"
    if "interval" in lowered and any(word in lowered for word in ("not supported", "invalid", "unsupported")):
        return "TWELVEDATA_INTERVAL_UNSUPPORTED"
    if any(word in lowered for word in ("not available", "access is not available", "no access")):
        return "TWELVEDATA_ACCESS_NOT_AVAILABLE"
    if any(word in lowered for word in ("plan", "subscription", "premium")):
        return "TWELVEDATA_PLAN_RESTRICTION"
    if any(word in lowered for word in ("empty", "no data", "values")):
        return "TWELVEDATA_EMPTY_DATA"
    return "TWELVEDATA_UNKNOWN_PROVIDER_ERROR"


def _http_error_message(exc: HTTPError) -> str:
    try:
        raw = exc.read()
        payload = json.loads(raw) if raw else {}
        if isinstance(payload, Mapping):
            return str(payload.get("message") or payload.get("code") or payload)
        return str(payload)
    except Exception:
        return str(exc.reason or "unknown provider error")


def _permanent_twelvedata_failure(message: str) -> bool:
    return any(code in message for code in (
        "TWELVEDATA_SYMBOL_NOT_FOUND", "TWELVEDATA_INTERVAL_UNSUPPORTED",
        "TWELVEDATA_ACCESS_NOT_AVAILABLE", "TWELVEDATA_PLAN_RESTRICTION",
    ))


def _twelvedata_failure_code(message: str) -> str:
    for code in (
        "TWELVEDATA_SYMBOL_NOT_FOUND", "TWELVEDATA_INTERVAL_UNSUPPORTED",
        "TWELVEDATA_ACCESS_NOT_AVAILABLE", "TWELVEDATA_PLAN_RESTRICTION",
    ):
        if code in message:
            return code.removeprefix("TWELVEDATA_")
    return "PROVIDER_UNAVAILABLE"


@dataclass(frozen=True)
class CandleSeries:
    """Validated ascending candle history for one instrument and timeframe."""

    symbol: str
    timeframe: Timeframe
    candles: Sequence[Candle]
    provider: str
    fetched_at: datetime

    def __post_init__(self) -> None:
        if not self.symbol:
            raise MarketDataError("A candle series requires a symbol.")
        if not self.candles:
            raise MarketDataError(f"{self.symbol} {self.timeframe.value} has no completed candles.")
        timestamps = [candle.timestamp for candle in self.candles]
        if timestamps != sorted(timestamps):
            raise MarketDataError("Candles must be strictly ascending by timestamp.")
        if len(set(timestamps)) != len(timestamps):
            raise MarketDataError("Candles must not contain duplicate timestamps.")

    @property
    def latest(self) -> Candle:
        return self.candles[-1]


@dataclass(frozen=True)
class MultiTimeframeData:
    """A coherent snapshot used by one market analysis run."""

    symbol: str
    series: Mapping[Timeframe, CandleSeries]
    fetched_at: datetime

    def __post_init__(self) -> None:
        if not self.symbol:
            raise MarketDataError("A multi-timeframe snapshot requires a symbol.")
        if not self.series:
            raise MarketDataError("A multi-timeframe snapshot cannot be empty.")
        mismatches = [
            timeframe.value
            for timeframe, candle_series in self.series.items()
            if candle_series.symbol != self.symbol or candle_series.timeframe != timeframe
        ]
        if mismatches:
            raise MarketDataError(f"Series metadata mismatch: {', '.join(mismatches)}")

    def get(self, timeframe: Timeframe) -> CandleSeries:
        try:
            return self.series[timeframe]
        except KeyError as exc:
            raise MarketDataError(f"Missing {timeframe.value} data for {self.symbol}.") from exc


def normalize_candles(
    raw_candles: Iterable[Mapping[str, object]],
    *,
    symbol: str,
    timeframe: Timeframe,
    provider: str,
    fetched_at: datetime | None = None,
) -> CandleSeries:
    """Normalize raw provider records into a sorted series of completed candles.

    Each raw record must explicitly provide ``completed=True``.  The provider
    adapter is responsible for determining that status from its own API; V2
    will reject ambiguous records rather than make an unsafe assumption.
    """

    candles: list[Candle] = []
    for raw in raw_candles:
        if raw.get("completed") is not True:
            continue
        try:
            timestamp = _parse_timestamp(raw["timestamp"])
            candles.append(
                Candle(
                    timestamp=timestamp,
                    open=float(raw["open"]),
                    high=float(raw["high"]),
                    low=float(raw["low"]),
                    close=float(raw["close"]),
                    volume=float(raw["volume"]) if raw.get("volume") is not None else None,
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise MarketDataError(f"Invalid {provider} candle for {symbol} {timeframe.value}: {raw!r}") from exc

    return CandleSeries(
        symbol=symbol,
        timeframe=timeframe,
        candles=tuple(sorted(candles, key=lambda candle: candle.timestamp)),
        provider=provider,
        fetched_at=fetched_at or datetime.now(UTC),
    )


def _parse_timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, str):
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise MarketDataError("Candle timestamp must be an ISO-8601 string or datetime.")

    if timestamp.tzinfo is None:
        raise MarketDataError("Candle timestamp must include a timezone.")
    return timestamp.astimezone(UTC)

