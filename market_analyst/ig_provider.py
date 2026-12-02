"""IG REST market-data-only provider.

Only session, market discovery, market snapshot and historical-price
endpoints are implemented.  This module deliberately has no dealing methods.
"""

from __future__ import annotations

import json
import hashlib
import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from .commodity_store import CommodityCandleStore, IG_CANONICAL_SOURCES
from .decision import ExecutionQuality
from .ig_streaming import IGStreamingManager, IG_STREAM_SYMBOLS
from .market_data import MarketDataUnavailable, evaluate_freshness
from .models import Candle, Timeframe


LOG = logging.getLogger("market_analyst.ig")

IG_BASE_URLS: Mapping[str, str] = {
    "DEMO": "https://demo-api.ig.com/gateway/deal",
    "LIVE": "https://api.ig.com/gateway/deal",
}

_IG_FOREX_SYMBOLS = (
    "EUR/USD", "GBP/USD", "USD/JPY", "USD/CHF", "USD/CAD", "AUD/USD", "NZD/USD",
    "EUR/JPY", "GBP/JPY", "AUD/JPY", "NZD/JPY", "CAD/JPY", "CHF/JPY",
    "EUR/GBP", "EUR/AUD", "EUR/CAD", "EUR/CHF", "EUR/NZD",
    "GBP/AUD", "GBP/CAD", "GBP/CHF", "GBP/NZD", "AUD/CAD", "AUD/CHF",
    "AUD/NZD", "NZD/CAD", "NZD/CHF", "CAD/CHF", "USD/NOK", "USD/SEK", "EUR/SEK",
    "EUR/NOK", "GBP/SEK",
)

_IG_STREAM_SYMBOLS = IG_STREAM_SYMBOLS

IG_MT5_SYMBOLS: Mapping[str, str] = {
    **{symbol: symbol.replace("/", "") for symbol in _IG_FOREX_SYMBOLS},
    "GER40": "GER40", "US30": "US30", "NAS100": "NAS100", "SPX500": "SPX500",
    "UK100": "UK100", "JPN225": "JPN225", "FRA40": "FRA40", "EU50": "EU50",
    "AUS200": "AUS200", "HK50": "HK50", "BTC/USD": "BTCUSD", "ETH/USD": "ETHUSD",
    "XAU/USD": "XAUUSD", "XAG/USD": "XAGUSD", "WTI": "USOIL",
    "BRENT": "UKOIL", "NATGAS": "NATGAS",
}

IG_SEARCH_ALIASES: Mapping[str, tuple[str, ...]] = {
    **{symbol: (symbol, symbol.replace("/", "")) for symbol in _IG_FOREX_SYMBOLS},
    "GER40": ("Germany 40", "DAX"),
    "US30": ("Wall Street", "US 30"),
    "NAS100": ("US Tech 100", "Nasdaq 100"),
    "SPX500": ("US 500", "S&P 500"),
    "UK100": ("FTSE 100", "UK 100"),
    "JPN225": ("Japan 225", "Nikkei 225"),
    "FRA40": ("France 40", "CAC 40"),
    "EU50": ("EU Stocks 50", "Euro Stoxx 50"),
    "AUS200": ("Australia 200", "ASX 200"),
    "HK50": ("Hong Kong HS50", "Hong Kong 50"),
    "BTC/USD": ("Bitcoin", "BTC/USD"),
    "ETH/USD": ("Ether", "Ethereum", "ETH/USD"),
    "XAU/USD": ("Spot Gold", "Gold"),
    "XAG/USD": ("Spot Silver", "Silver"),
    "WTI": ("US Oil", "Oil - US Crude", "US Crude"),
    "BRENT": ("Brent", "Oil - Brent Crude", "UK Oil"),
    "NATGAS": ("Natural Gas",),
}


@dataclass
class _HistoricalCircuitState:
    until: float = 0.0
    reason: str | None = None
    recovery_probe_used: bool = False
    lock: threading.RLock = field(default_factory=threading.RLock)


_HISTORICAL_CIRCUITS: dict[tuple[str, str], _HistoricalCircuitState] = {}
_HISTORICAL_CIRCUITS_LOCK = threading.Lock()


def _shared_historical_circuit(cache_path: Path, account_key: str) -> _HistoricalCircuitState:
    key = (str(cache_path.resolve()), account_key)
    with _HISTORICAL_CIRCUITS_LOCK:
        return _HISTORICAL_CIRCUITS.setdefault(key, _HistoricalCircuitState())


class IGUnavailable(MarketDataUnavailable):
    """Controlled IG authentication, discovery or market-data failure."""

    def __init__(
        self, message: str, *, category: str | None = None,
        http_status: int | None = None, error_code: str = "",
        provider_message: str = "",
    ) -> None:
        super().__init__(message)
        self.category = category
        self.http_status = http_status
        self.error_code = error_code
        self.provider_message = provider_message


class IGRateLimited(IGUnavailable):
    """IG rejected a market-data request because its allowance was exceeded."""

    def __init__(
        self, message: str, *, http_status: int | None = None,
        error_code: str = "", provider_message: str = "",
    ) -> None:
        super().__init__(
            message, category="IG_RATE_LIMITED", http_status=http_status,
            error_code=error_code, provider_message=provider_message,
        )


@dataclass(frozen=True)
class IGMarket:
    canonical_symbol: str
    ig_market_name: str
    ig_epic: str
    mt5_symbol: str


class IGMarketDataProvider:
    """Authenticated, persistent and closed-candle IG market-data adapter."""

    _SOURCE = {
        Timeframe.WEEKLY: ("WEEK", 604800),
        Timeframe.DAILY: ("DAY", 86400),
        Timeframe.H4: ("HOUR_4", 14400),
        Timeframe.H1: ("HOUR", 3600),
        Timeframe.M15: ("MINUTE_15", 900),
        Timeframe.M5: ("MINUTE_5", 300),
    }
    _TTL = {
        Timeframe.WEEKLY: 604800, Timeframe.DAILY: 86400,
        Timeframe.H4: 14400, Timeframe.H1: 3600,
        Timeframe.M15: 900, Timeframe.M5: 300,
    }

    def __init__(
        self, *, cache_path: str | Path | None = None, transport=None,
        environment: str | None = None,
    ) -> None:
        requested_environment = (environment or os.getenv("IG_ENVIRONMENT", "DEMO")).strip().upper()
        self.environment = requested_environment if requested_environment in IG_BASE_URLS else "DEMO"
        self.base_url = IG_BASE_URLS[self.environment]
        self.api_key = os.getenv("IG_API_KEY", "").strip()
        self.identifier = os.getenv("IG_IDENTIFIER", "").strip()
        self.password = os.getenv("IG_PASSWORD", "")
        self.timeout = max(1.0, float(os.getenv("IG_HTTP_TIMEOUT_SEC", "15")))
        state_dir = Path(os.getenv("V2_STATE_DIR", "."))
        self.cache_path = Path(cache_path) if cache_path else state_dir / "ig_market_data.sqlite3"
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self._transport = transport or urlopen
        self._cst = ""
        self._security_token = ""
        self._lightstreamer_endpoint = ""
        self._account_id = ""
        self._account_type = "UNKNOWN"
        self._history_offset_minutes = None
        self._rest_call_lock=threading.Lock()
        self._rest_call_times=[]
        self._rest_retry_until=0.0
        self._rest_budget_last_log=0.0
        self._authenticated = False
        self._auth_cooldown_until = 0.0
        self._auth_cooldown_last_log = 0.0
        self._markets: dict[str, IGMarket | None] = {}
        self._discovery_failures: dict[str, str] = {}
        self._auth_failure_reason = "MISSING_CREDENTIALS" if not self.configured else None
        self._auth_provider_code = ""
        self._auth_provider_message = ""
        self._metrics = self._empty_metrics()
        account_key = hashlib.sha256(
            f"{self.environment}|{self.identifier}|{self.api_key}".encode("utf-8"),
        ).hexdigest()[:16]
        self._historical_state = _shared_historical_circuit(self.cache_path, account_key)
        self._historical_skip_logs: set[tuple[str, Timeframe]] = set()
        self._historical_symbols_affected: set[str] = set()
        self._bootstrap_points_planned = 0
        self._gap_repairs = 0
        self._sparse_repair_attempted: set[tuple[str, Timeframe, datetime]] = set()
        self._chart_freshness_logs: set[tuple[str, datetime | None, datetime | None]] = set()
        self.candle_store = CommodityCandleStore(
            sqlite_path=self.cache_path.with_name("commodity_candles.sqlite3"),
        )
        self.stream = IGStreamingManager(self, self.candle_store)
        self._initialize()

    @staticmethod
    def _empty_metrics() -> dict[str, int]:
        return {
            "http_requests": 0, "cache_hits": 0, "cache_misses": 0, "reauth": 0,
            "historical_requests": 0, "historical_skips": 0, "historical_403": 0,
            "canonical_db_hits": 0, "canonical_db_misses": 0,
            "historical_points_requested": 0, "gap_repairs": 0,
        }

    @property
    def _historical_circuit_until(self) -> float:
        return self._historical_state.until

    @_historical_circuit_until.setter
    def _historical_circuit_until(self, value: float) -> None:
        self._historical_state.until = float(value)

    @property
    def _historical_circuit_reason(self) -> str | None:
        return self._historical_state.reason

    @_historical_circuit_reason.setter
    def _historical_circuit_reason(self, value: str | None) -> None:
        self._historical_state.reason = value

    @property
    def _historical_recovery_probe_used(self) -> bool:
        return self._historical_state.recovery_probe_used

    @_historical_recovery_probe_used.setter
    def _historical_recovery_probe_used(self, value: bool) -> None:
        self._historical_state.recovery_probe_used = bool(value)

    @property
    def configured(self) -> bool:
        return bool(self.api_key and self.identifier and self.password)

    @property
    def authenticated(self) -> bool:
        return self._authenticated

    @property
    def auth_failure_reason(self) -> str | None:
        return self._auth_failure_reason

    def discovery_failure_reason(self, symbol: str) -> str | None:
        return self._discovery_failures.get(symbol)

    @property
    def lightstreamer_endpoint(self) -> str:
        return self._lightstreamer_endpoint

    @property
    def account_id(self) -> str:
        return self._account_id

    @property
    def streaming_password(self) -> str:
        if not self._cst or not self._security_token:
            return ""
        return f"CST-{self._cst}|XST-{self._security_token}"

    def startup(self) -> None:
        LOG.info(
            "IG_CONFIG | api_key_present=%s | identifier_present=%s | "
            "password_present=%s | environment=%s",
            str(bool(self.api_key)).lower(), str(bool(self.identifier)).lower(),
            str(bool(self.password)).lower(), self.environment,
        )
        authenticated = self.authenticate() if self.configured else False
        LOG.info(
            "IG_STATUS | environment=%s | authenticated=%s",
            self.environment, str(authenticated).lower(),
        )
        if not authenticated:
            suffix = ""
            if self._auth_provider_code:
                suffix += f" | provider_code={self._auth_provider_code}"
            if self._auth_provider_message:
                suffix += f" | provider_message={self._auth_provider_message}"
            LOG.warning(
                "IG_AUTH_STATUS | status=FAILED | reason=%s%s",
                self._auth_failure_reason or "AUTHENTICATION_FAILED", suffix,
            )
        if authenticated:
            # Audited commodities and the major indices with unreliable Yahoo
            # intraday publication are pre-discovered for persistent CHART data.
            # Every other instrument remains lazy until a final IG quote is needed.
            for symbol in _IG_STREAM_SYMBOLS:
                try:
                    self.discover_market(symbol)
                except IGRateLimited:
                    LOG.warning("IG_RATE_LIMITED | stage=market_discovery | action=STOP_STARTUP_DISCOVERY")
                    break
                except IGUnavailable as exc:
                    LOG.warning(
                        "IG_MARKET_DISCOVERY | symbol=%s | status=UNAVAILABLE | error_type=%s",
                        symbol, type(exc).__name__,
                    )
        persistence = self.candle_store.status()
        LOG.info(
            "PERSISTENCE_STATUS | backend=%s | persistent=%s | commodity_candles=%s | reason=%s",
            persistence.backend, str(persistence.persistent).lower(),
            persistence.candle_count, persistence.reason,
        )
        LOG.info(
            "IG_STREAM_CONFIG | enabled=%s | symbols=%s | database_backend=%s | "
            "bootstrap_points_per_tf=%s | bootstrap_max_points=%s",
            str(self.stream.enabled).lower(), len(_IG_STREAM_SYMBOLS), persistence.backend,
            _env_int("IG_COMMODITY_BOOTSTRAP_POINTS_PER_TF", 260),
            _env_int("IG_COMMODITY_BOOTSTRAP_MAX_POINTS", 8000),
        )
        if authenticated:
            self.stream.start()

    def authenticate(self, *, force: bool = False) -> bool:
        if self._authenticated and not force:
            return True
        now_mono = time.monotonic()
        if now_mono < self._auth_cooldown_until:
            remaining = max(0.0, self._auth_cooldown_until - now_mono)
            # Log at most once per 30s so one failed account does not flood every
            # symbol/timeframe route while Yahoo fallback remains available.
            if now_mono - self._auth_cooldown_last_log >= 30.0:
                self._auth_cooldown_last_log = now_mono
                LOG.warning(
                    "IG_AUTH_CIRCUIT_OPEN | remaining_seconds=%.1f | action=SKIP_AUTH_AND_FALLBACK",
                    remaining,
                )
            self._authenticated = False
            self._auth_failure_reason = "AUTH_COOLDOWN"
            return False
        if not self.configured:
            self._authenticated = False
            self._auth_failure_reason = "MISSING_CREDENTIALS"
            return False
        self._auth_failure_reason = None
        self._auth_provider_code = ""
        self._auth_provider_message = ""
        payload = json.dumps({"identifier": self.identifier, "password": self.password}).encode("utf-8")
        request = Request(
            f"{self.base_url}/session", data=payload, method="POST",
            headers={
                "X-IG-API-KEY": self.api_key, "Version": "2",
                "Content-Type": "application/json", "Accept": "application/json; charset=UTF-8",
            },
        )
        try:
            response, session_payload = self._perform(request)
            headers = response.headers
            self._cst = str(headers.get("CST", ""))
            self._security_token = str(headers.get("X-SECURITY-TOKEN", ""))
            self._authenticated = bool(self._cst and self._security_token)
            if self._authenticated:
                self._auth_cooldown_until = 0.0
                self._auth_cooldown_last_log = 0.0
            self._lightstreamer_endpoint = str(session_payload.get("lightstreamerEndpoint") or "")
            self._account_id = str(
                session_payload.get("currentAccountId")
                or session_payload.get("accountId") or self.identifier
            )
            accounts=session_payload.get("accounts") or ()
            self._account_type=next((str(a.get("accountType") or "UNKNOWN").upper()
                for a in accounts if isinstance(a,Mapping) and a.get("accountId")==self._account_id),"UNKNOWN")
            offset=_number(session_payload.get("timezoneOffset"))
            if isinstance(session_payload.get("timezoneOffset"),bool):offset=None
            if offset is not None and -14<=offset<=14 and (offset*60)%15==0:
                self._history_offset_minutes=int(offset*60)
                LOG.info("IG_ACCOUNT_TIMEZONE | offset_minutes=%s | source=SESSION_METADATA",
                         self._history_offset_minutes)
            else:self._history_offset_minutes=None
            LOG.info("IG_ACCOUNT_PRODUCT | account_type=%s | environment=%s",self._account_type,self.environment)
            LOG.info(
                "IG_AUTH_HTTP | status=%s | success=%s",
                response.status, str(self._authenticated).lower(),
            )
            if not self._authenticated:
                self._auth_failure_reason = "AUTHENTICATION_FAILED"
                self._auth_provider_message = "Session tokens were not returned."
        except HTTPError as exc:
            provider_code, provider_message = _http_error_fields(exc)
            self._authenticated = False
            self._cst = self._security_token = ""
            self._lightstreamer_endpoint = self._account_id = ""
            self._auth_failure_reason = "HTTP_ERROR"
            secrets = (self.api_key, self.identifier, self.password, self._cst, self._security_token)
            self._auth_provider_code = _safe_diagnostic(provider_code, secrets)
            self._auth_provider_message = _safe_diagnostic(provider_message, secrets)
            if exc.code in {401, 403}:
                cooldown_seconds = max(30, _env_int("IG_AUTH_FAILURE_COOLDOWN_SEC", 300))
                self._auth_cooldown_until = max(
                    self._auth_cooldown_until, time.monotonic() + cooldown_seconds,
                )
                LOG.warning(
                    "IG_AUTH_CIRCUIT_OPENED | status=%s | cooldown_seconds=%s | action=FALLBACK",
                    exc.code, cooldown_seconds,
                )
            LOG.warning("IG_AUTH_HTTP | status=%s | success=false", exc.code)
        except Exception as exc:
            self._authenticated = False
            self._cst = self._security_token = ""
            self._lightstreamer_endpoint = self._account_id = ""
            self._auth_failure_reason = "AUTHENTICATION_FAILED"
            self._auth_provider_message = type(exc).__name__
            LOG.warning("IG_AUTH_HTTP | status=unavailable | success=false")
        return self._authenticated

    def discover_market(self, symbol: str) -> IGMarket | None:
        if symbol not in IG_SEARCH_ALIASES:
            return None
        if symbol in self._markets:
            return self._markets[symbol]
        cached = self._read_discovery(symbol)
        if cached is not None:
            self._markets[symbol] = cached
            self._discovery_failures.pop(symbol, None)
            LOG.info(
                "IG_MARKET_DISCOVERY | symbol=%s | status=FOUND | market_name=%s | epic=%s | source=cache",
                symbol, cached.ig_market_name, cached.ig_epic,
            )
            return cached
        if not self.authenticate():
            self._discovery_failures[symbol] = "IG_AUTH_FAILED"
            LOG.warning(
                "IG_MARKET_DISCOVERY | symbol=%s | status=UNAVAILABLE | reason=IG_AUTH_FAILED",
                symbol,
            )
            return None
        unavailable_reason = None
        for alias in IG_SEARCH_ALIASES[symbol]:
            try:
                payload = self._request("GET", "/markets", version="1", params={"searchTerm": alias})
            except IGRateLimited as exc:
                # A provider allowance error applies to the account, not just
                # the current alias.  Stop discovery immediately so one 429
                # cannot trigger a burst of additional market searches.
                self._discovery_failures[symbol] = "IG_RATE_LIMITED"
                LOG.warning(
                    "IG_MARKET_DISCOVERY | symbol=%s | status=UNAVAILABLE | reason=IG_RATE_LIMITED",
                    symbol,
                )
                raise
            except IGUnavailable as exc:
                unavailable_reason = _provider_failure_reason(exc)
                continue
            match = _select_market(symbol, alias, payload.get("markets", ()))
            if match is None:
                continue
            market = IGMarket(symbol, str(match["instrumentName"]), str(match["epic"]), IG_MT5_SYMBOLS[symbol])
            self._write_discovery(market)
            self._markets[symbol] = market
            self._discovery_failures.pop(symbol, None)
            LOG.info(
                "IG_MARKET_DISCOVERY | symbol=%s | status=FOUND | market_name=%s | epic=%s",
                symbol, market.ig_market_name, market.ig_epic,
            )
            return market
        if unavailable_reason:
            self._discovery_failures[symbol] = unavailable_reason
            LOG.warning(
                "IG_MARKET_DISCOVERY | symbol=%s | status=UNAVAILABLE | reason=%s",
                symbol, unavailable_reason,
            )
            return None
        self._markets[symbol] = None
        self._discovery_failures[symbol] = "IG_MARKET_NOT_FOUND"
        LOG.info("IG_MARKET_DISCOVERY | symbol=%s | status=NOT_FOUND", symbol)
        return None

    def get_completed_candles(
        self, symbol: str, timeframe: Timeframe, limit: int,
        *, minimum_refresh_seconds: int | None = None,
    ) -> Sequence[Candle]:
        canonical = self.candle_store.completed_candles(
            symbol, timeframe, limit, sources=IG_CANONICAL_SOURCES,
        )
        if timeframe in {Timeframe.DAILY, Timeframe.WEEKLY} and len(canonical) >= limit:
            canonical = self._maintain_sparse_close(symbol, timeframe, limit, canonical)
        if len(canonical) >= limit and _canonical_is_fresh(canonical[-1], timeframe):
            self._metrics["canonical_db_hits"] += 1
            LOG.info(
                "COMMODITY_DATA_ROUTE | symbol=%s | timeframe=%s | "
                "source=IG_CANONICAL | rows=%s | fresh=true",
                symbol, timeframe.value, len(canonical),
            )
            return canonical[-limit:]
        self._metrics["canonical_db_misses"] += 1
        cached = self.cached_candles(
            symbol, timeframe, limit, allow_stale=False,
            minimum_refresh_seconds=minimum_refresh_seconds,
        )
        if cached is not None:
            self.candle_store.upsert(symbol, timeframe, cached, source="IG_REST")
            return cached
        # The account allowance circuit is checked before discovery/auth so a
        # historical candle request can move straight to the router fallback.
        if not self._historical_network_permitted(symbol, timeframe):
            event = "IG_GAP_REPAIR_DEFERRED" if canonical else "IG_BOOTSTRAP_DEFERRED"
            LOG.info(
                "%s | symbol=%s | timeframe=%s | reason=HISTORICAL_CIRCUIT_OPEN",
                event, symbol, timeframe.value,
            )
            raise IGUnavailable(
                f"IG_HISTORICAL_UNAVAILABLE | symbol={symbol} | timeframe={timeframe.value} "
                "| reason=ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED",
                category="IG_HISTORICAL_UNAVAILABLE",
                error_code="error.public-api.exceeded-account-historical-data-allowance",
                provider_message="IG historical allowance circuit is active.",
            )
        market = self.discover_market(symbol)
        if market is None:
            failure = self.discovery_failure_reason(symbol) or "IG_MARKET_NOT_FOUND"
            category = {
                "IG_AUTH_FAILED": "IG_AUTH_UNAVAILABLE",
                "IG_RATE_LIMITED": "IG_RATE_LIMITED",
                "IG_MARKET_NOT_FOUND": "IG_UNSUPPORTED_EPIC",
            }.get(failure, "IG_UNKNOWN_ERROR")
            exc = IGUnavailable(
                f"{category} | symbol={symbol}", category=category,
                error_code=failure, provider_message="No usable IG epic was discovered.",
            )
            self._log_price_error(symbol, None, timeframe, self._SOURCE[timeframe][0], exc)
            raise exc
        resolution, seconds = self._SOURCE[timeframe]
        existing = len(canonical)
        target = min(limit, _env_int("IG_COMMODITY_BOOTSTRAP_POINTS_PER_TF", 260))
        source_limit = max(1, min(limit + 2, max(0, target - existing) + 2))
        is_gap_repair = False
        if timeframe == Timeframe.M5 and canonical:
            expected = _latest_completed_boundary(datetime.now(UTC), 300)
            latest = canonical[-1].timestamp.astimezone(UTC)
            missing = max(0, int((expected - latest).total_seconds() // 300) - 1)
            dealing_status = self.stream.dealing_status(symbol)
            market_open = bool(
                dealing_status
                and dealing_status.get("price_connected")
                and dealing_status.get("market_active")
            )
            if missing and market_open:
                is_gap_repair = True
                source_limit = min(limit + 2, 60, max(source_limit, missing + 2))
                self._metrics["gap_repairs"] += 1
                LOG.info(
                    "IG_STREAM_GAP | symbol=%s | from=%s | to=%s | missing_bars=%s",
                    symbol, (latest + timedelta(minutes=5)).isoformat(),
                    expected.isoformat(), missing,
                )
                LOG.info(
                    "IG_GAP_REPAIR | symbol=%s | timeframe=M5 | from=%s | to=%s | "
                    "missing_bars=%s | points_requested=%s",
                    symbol, (latest + timedelta(minutes=5)).isoformat(),
                    expected.isoformat(), missing, source_limit,
                )
        if not self._bootstrap_network_permitted(source_limit, gap_repair=is_gap_repair):
            LOG.info(
                "IG_BOOTSTRAP_DEFERRED | symbol=%s | timeframe=%s | reason=BOOTSTRAP_BUDGET",
                symbol, timeframe.value,
            )
            raise IGUnavailable(
                "IG_HISTORICAL_UNAVAILABLE | reason=BOOTSTRAP_BUDGET",
                category="IG_HISTORICAL_UNAVAILABLE",
            )
        try:
            self._metrics["historical_requests"] += 1
            self._metrics["historical_points_requested"] += source_limit
            if not is_gap_repair:
                self._bootstrap_points_planned += source_limit
            LOG.info(
                "IG_RESOLUTION_ROUTE | symbol=%s | timeframe=%s | "
                "requested_resolution=%s | actual_resolution=%s | direct=true",
                symbol, timeframe.value, resolution, resolution,
            )
            payload = self._request(
                "GET", f"/prices/{quote(market.ig_epic, safe='')}/{resolution}/{source_limit}",
                version="2",
            )
        except IGUnavailable as exc:
            if _is_historical_allowance_error(exc.error_code):
                self._metrics["historical_403"] += 1
                self._historical_symbols_affected.add(symbol)
                self._open_historical_circuit()
            self._log_price_error(symbol, market, timeframe, resolution, exc)
            raise
        delta = tuple(_parse_prices(
            payload.get("prices", ()), seconds, datetime.now(UTC),
            local_offset_minutes=self._history_offset_minutes,
        )[-limit:])
        if not delta and timeframe in {Timeframe.M5,Timeframe.M15}:
            delta=self._recover_empty_intraday(market,timeframe,seconds,source_limit,payload)
        if not delta:
            exc = IGUnavailable(
                f"IG_HISTORICAL_UNAVAILABLE | symbol={symbol} | timeframe={timeframe.value}",
                category="IG_HISTORICAL_UNAVAILABLE", http_status=200,
                error_code="IG_EMPTY_DATA", provider_message="No completed candles returned.",
            )
            self._log_price_error(symbol, market, timeframe, resolution, exc)
            raise exc
        self.candle_store.upsert(symbol, timeframe, delta, source="IG_REST")
        # A freshness/gap request is intentionally small.  It is only a delta,
        # never the completed-series response.  Re-read the coherent canonical
        # family after upsert so the router receives the full requested depth.
        candles = self.candle_store.completed_candles(
            symbol, timeframe, limit, sources=IG_CANONICAL_SOURCES,
        )
        if not candles:
            candles = delta[-limit:]
        self._write_candles(
            symbol, timeframe, limit, candles, minimum_refresh_seconds,
        )
        self._recover_historical_circuit()
        LOG.info(
            "IG_CANDLES | symbol=%s | timeframe=%s | epic=%s | rows=%s | "
            "latest_timestamp=%s | delta_rows=%s | status=SUCCESS",
            symbol, timeframe.value, market.ig_epic, len(candles),
            candles[-1].timestamp.isoformat(), len(delta),
        )
        return tuple(candles[-limit:])

    def repair_intraday_gap(self,symbol,limit=260,*,minimum_points=6,missing_tail_only=False):
        """Fetch one explicit UTC window per M5 boundary after a stale store read."""
        now=datetime.now(UTC);boundary=_latest_completed_boundary(now,300)
        attempts=getattr(self,"_intraday_gap_attempts",None)
        if attempts is None:self._intraday_gap_attempts={};attempts=self._intraday_gap_attempts
        if attempts.get(symbol)==boundary:
            return self.candle_store.completed_candles(symbol,Timeframe.M5,limit,sources=IG_CANONICAL_SOURCES)
        attempts[symbol]=boundary
        latest=self.candle_store.latest(symbol,Timeframe.M5)
        gap=int((boundary-latest.timestamp).total_seconds()//300) if latest else min(limit,60)
        points=min(60,max(6,gap+2,min(60,int(minimum_points))))
        if missing_tail_only:
            if latest is None or not 1 <= gap <= 6:
                return ()
            points = gap
        start=boundary-timedelta(minutes=5*(points-1))
        if os.getenv("IG_COLLECTOR_ARCHIVE_ENABLED", "false").lower() == "true":
            restored = self.candle_store.restore_stream_window(symbol, start, boundary)
            if restored:
                cached = self.candle_store.completed_candles(
                    symbol, Timeframe.M5, limit, sources=IG_CANONICAL_SOURCES)
                stamps = {candle.timestamp for candle in cached}
                LOG.info("IG_ARCHIVE_REPAIR | symbol=%s | restored=%s", symbol, restored)
                if all(start + timedelta(minutes=5 * n) in stamps for n in range(points)):
                    return cached
        if (not self._historical_network_permitted(symbol,Timeframe.M5)
                or not self._bootstrap_network_permitted(points,gap_repair=True)):
            return ()
        market=self.discover_market(symbol)
        if market is None:return ()
        offset=getattr(self,"_history_offset_minutes",None)
        request_shift=timedelta(minutes=offset if offset is not None else 0)
        params=dict(resolution="MINUTE_5",pageSize=points,pageNumber=1,
                    **{"from":(start+request_shift).strftime("%Y-%m-%dT%H:%M:%S"),
                       "to":((boundary+timedelta(seconds=299) if missing_tail_only else now)+request_shift).strftime("%Y-%m-%dT%H:%M:%S")})
        path="/prices/"+quote(market.ig_epic,safe="")+"?"+urlencode(params)
        self._metrics["historical_requests"]+=1
        self._metrics["historical_points_requested"]+=points
        try:
            result=self._request("GET",path,version="3")
        except IGUnavailable as exc:
            if _is_historical_allowance_error(exc.error_code):
                self._metrics["historical_403"]+=1
                self._historical_symbols_affected.add(symbol)
                self._open_historical_circuit()
            self._log_price_error(symbol,market,Timeframe.M5,"MINUTE_5",exc)
            return ()
        prices=result.get("prices",())
        utc_rows=[r for r in prices if isinstance(r,Mapping) and r.get("snapshotTimeUTC")] if isinstance(prices,(list,tuple)) else []
        candles=_parse_prices(utc_rows,300,now)
        if (latest is not None and (boundary-latest.timestamp).total_seconds()>=1800
                and (not candles or candles[-1].timestamp<boundary)):
            from .market_recovery import recover_cached_market
            recovered=recover_cached_market(self,symbol,market,now=now,boundary=boundary,
                start=start,points=points,reference=latest.close,last_candle_at=latest.timestamp)
            if recovered:candles=recovered
        if candles:self.candle_store.upsert(symbol,Timeframe.M5,candles,source="IG_REST")
        LOG.info("IG_M5_UTC_GAP_REPAIR | symbol=%s | requested_from=%s | requested_to=%s | "
                 "rows=%s | completed=%s | latest=%s | expected=%s | account_offset_minutes=%s",
                 symbol,params["from"],params["to"],len(utc_rows),len(candles),
                 candles[-1].timestamp.isoformat() if candles else "missing",boundary.isoformat(),offset)
        return self.candle_store.completed_candles(symbol,Timeframe.M5,limit,sources=IG_CANONICAL_SOURCES)

    def repair_hourly_tail(self,symbol,limit=260):
        """Read real broker H1 bars; never invent missing underlying M5 bars."""
        now=datetime.now(UTC);slot=_latest_completed_boundary(now,300)
        attempts=getattr(self,"_hourly_repair_attempts",None)
        if attempts is None:self._hourly_repair_attempts={};attempts=self._hourly_repair_attempts
        if attempts.get(symbol)==slot:
            return self.candle_store.completed_candles(symbol,Timeframe.H1,limit,sources=IG_CANONICAL_SOURCES)
        attempts[symbol]=slot
        if not self._historical_network_permitted(symbol,Timeframe.H1) or not self._bootstrap_network_permitted(8,gap_repair=True):return ()
        market=self.discover_market(symbol)
        if market is None:return ()
        boundary=_latest_completed_boundary(now,3600)
        shift=timedelta(minutes=self._history_offset_minutes or 0)
        params=dict(resolution="HOUR",pageSize=8,pageNumber=1,
            **{"from":(boundary-timedelta(hours=5)+shift).strftime("%Y-%m-%dT%H:%M:%S"),
               "to":(now+shift).strftime("%Y-%m-%dT%H:%M:%S")})
        self._metrics["historical_requests"]+=1;self._metrics["historical_points_requested"]+=8
        try:result=self._request("GET","/prices/"+quote(market.ig_epic,safe="")+"?"+urlencode(params),version="3")
        except IGUnavailable as exc:
            if _is_historical_allowance_error(exc.error_code):self._open_historical_circuit()
            self._log_price_error(symbol,market,Timeframe.H1,"HOUR",exc)
            return ()
        prices=result.get("prices",())
        utc=[r for r in prices if isinstance(r,Mapping) and r.get("snapshotTimeUTC")] if isinstance(prices,(list,tuple)) else []
        candles=_parse_prices(utc,3600,now)
        if candles:self.candle_store.upsert(symbol,Timeframe.H1,candles,source="IG_REST")
        LOG.info("IG_H1_UTC_TAIL_REPAIR | symbol=%s | completed=%s | latest=%s | expected=%s",symbol,len(candles),
                 candles[-1].timestamp.isoformat() if candles else "missing",boundary.isoformat())
        return self.candle_store.completed_candles(symbol,Timeframe.H1,limit,sources=IG_CANONICAL_SOURCES)

    def _recover_empty_intraday(self,market,timeframe,seconds,source_limit,payload):
        """One bounded UTC v3 read when the v2 tail contains no usable closes."""
        rows=payload.get("prices",())
        rows=rows if isinstance(rows,(list,tuple)) else ()
        latest=next((r for r in reversed(rows) if isinstance(r,Mapping)),{})
        LOG.warning("IG_INTRADAY_EMPTY_TAIL | symbol=%s | timeframe=%s | rows=%s | "
                    "latest_utc=%s | latest_local=%s | action=TRY_UTC_V3",
                    market.canonical_symbol,timeframe.value,len(rows),
                    _safe_diagnostic(str(latest.get("snapshotTimeUTC","missing")),())[:48],
                    _safe_diagnostic(str(latest.get("snapshotTime","missing")),())[:48])
        points=min(60,max(6,source_limit))
        if (not self._historical_network_permitted(market.canonical_symbol,timeframe)
                or not self._bootstrap_network_permitted(points,gap_repair=True)):
            return ()
        self._metrics["historical_requests"]+=1
        self._metrics["historical_points_requested"]+=points
        resolution=self._SOURCE[timeframe][0]
        path="/prices/"+quote(market.ig_epic,safe="")+"?"+urlencode(dict(
            resolution=resolution,max=points,pageSize=points,pageNumber=1))
        try:
            result=self._request("GET",path,version="3")
        except IGUnavailable as exc:
            if _is_historical_allowance_error(exc.error_code):
                self._metrics["historical_403"]+=1
                self._historical_symbols_affected.add(market.canonical_symbol)
                self._open_historical_circuit()
            self._log_price_error(market.canonical_symbol,market,timeframe,resolution,exc)
            return ()
        prices=result.get("prices",())
        utc_rows=[r for r in prices if isinstance(r,Mapping) and r.get("snapshotTimeUTC")] if isinstance(prices,(list,tuple)) else []
        candles=_parse_prices(utc_rows,seconds,datetime.now(UTC))
        LOG.info("IG_INTRADAY_RECOVERY | symbol=%s | timeframe=%s | endpoint_version=3 | "
                 "rows=%s | completed=%s | latest=%s",
                 market.canonical_symbol,timeframe.value,len(utc_rows),len(candles),
                 candles[-1].timestamp.isoformat() if candles else "missing")
        return candles

    def _maintain_sparse_close(
        self, symbol: str, timeframe: Timeframe, limit: int,
        canonical: Sequence[Candle], *, now: datetime | None = None,
    ) -> Sequence[Candle]:
        """Repair a newly expected D1/W1 close without repeating a full bootstrap."""
        now = (now or datetime.now(UTC)).astimezone(UTC)
        expected = _expected_sparse_close_boundary(timeframe, now)
        latest = canonical[-1].timestamp.astimezone(UTC)
        if latest >= expected:
            return canonical
        key = (symbol, timeframe, expected)
        if key in self._sparse_repair_attempted:
            return canonical
        if not self._historical_network_permitted(symbol, timeframe):
            LOG.info(
                "IG_SPARSE_CLOSE_REPAIR_DEFERRED | symbol=%s | timeframe=%s | "
                "reason=HISTORICAL_CIRCUIT_OPEN",
                symbol, timeframe.value,
            )
            return canonical
        resolution, seconds = self._SOURCE[timeframe]
        missing_intervals = max(1, int((expected - latest).total_seconds() // seconds))
        points_requested = min(
            max(1, _env_int("IG_SPARSE_CLOSE_REPAIR_MAX_POINTS", 3)),
            missing_intervals,
        )
        if not self._bootstrap_network_permitted(points_requested, gap_repair=True):
            LOG.info(
                "IG_SPARSE_CLOSE_REPAIR_DEFERRED | symbol=%s | timeframe=%s | "
                "reason=HISTORICAL_RESERVE",
                symbol, timeframe.value,
            )
            return canonical
        market = self.discover_market(symbol)
        if market is None:
            return canonical
        self._sparse_repair_attempted.add(key)
        LOG.info(
            "IG_SPARSE_CLOSE_REPAIR | symbol=%s | timeframe=%s | points_requested=%s | "
            "reason=EXPECTED_COMPLETED_BOUNDARY_ADVANCED",
            symbol, timeframe.value, points_requested,
        )
        try:
            self._metrics["historical_requests"] += 1
            self._metrics["historical_points_requested"] += points_requested
            payload = self._request(
                "GET",
                f"/prices/{quote(market.ig_epic, safe='')}/{resolution}/{points_requested}",
                version="2",
            )
        except IGUnavailable as exc:
            if _is_historical_allowance_error(exc.error_code):
                self._metrics["historical_403"] += 1
                self._historical_symbols_affected.add(symbol)
                self._open_historical_circuit()
            self._log_price_error(symbol, market, timeframe, resolution, exc)
            return canonical
        repaired = _parse_prices(payload.get("prices", ()), seconds, now,
                                 local_offset_minutes=self._history_offset_minutes)
        if repaired:
            self.candle_store.upsert(symbol, timeframe, repaired, source="IG_REST")
            self._recover_historical_circuit()
            return self.candle_store.completed_candles(
                symbol, timeframe, limit, sources=IG_CANONICAL_SOURCES,
            )
        return canonical

    def cached_candles(
        self, symbol: str, timeframe: Timeframe, limit: int, *, allow_stale: bool = False,
        minimum_refresh_seconds: int | None = None,
    ) -> Sequence[Candle] | None:
        canonical = self.candle_store.completed_candles(
            symbol, timeframe, limit, sources=IG_CANONICAL_SOURCES,
        )
        if len(canonical) >= limit and (allow_stale or _canonical_is_fresh(canonical[-1], timeframe)):
            self._metrics["canonical_db_hits"] += 1
            return canonical[-limit:]
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute(
                "SELECT fetched_at,payload FROM ig_candle_cache WHERE symbol=? AND timeframe=? AND candle_limit=?",
                (symbol, timeframe.value, limit),
            ).fetchone()
        if not row:
            self._metrics["cache_misses"] += 1
            return None
        fetched_at = datetime.fromisoformat(row[0])
        ttl = minimum_refresh_seconds if minimum_refresh_seconds is not None else self._TTL[timeframe]
        if not allow_stale and datetime.now(UTC) - fetched_at >= timedelta(seconds=max(1, ttl)):
            self._metrics["cache_misses"] += 1
            return None
        try:
            candles = tuple(Candle(
                datetime.fromisoformat(item["timestamp"]), item["open"], item["high"],
                item["low"], item["close"], item.get("volume"),
            ) for item in json.loads(row[1]))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            self._metrics["cache_misses"] += 1
            return None
        self._metrics["cache_hits"] += 1
        return candles

    def cache_fetched_at(self, symbol: str, timeframe: Timeframe, limit: int) -> datetime | None:
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute(
                "SELECT fetched_at FROM ig_candle_cache WHERE symbol=? AND timeframe=? AND candle_limit=?",
                (symbol, timeframe.value, limit),
            ).fetchone()
        return datetime.fromisoformat(row[0]) if row else None

    def freshness_metadata(
        self, symbol: str, timeframe: Timeframe, limit: int, *,
        freshness_limit_seconds: int | None = None,
        now: datetime | None = None,
    ) -> Mapping[str, object]:
        """Separate persisted CHART history from its current analysis usability."""
        now = (now or datetime.now(UTC)).astimezone(UTC)
        canonical = self.candle_store.completed_candles(
            symbol, timeframe, max(1, limit), sources=IG_CANONICAL_SOURCES,
        )
        latest = canonical[-1].timestamp.astimezone(UTC) if canonical else None
        expected = (
            _latest_completed_boundary(now, 300)
            if timeframe == Timeframe.M5 else None
        )
        dealing_status = self.stream.dealing_status(symbol)
        market_open = (
            bool(dealing_status.get("market_active"))
            if dealing_status and dealing_status.get("price_connected") else None
        )
        limit_seconds = (
            freshness_limit_seconds
            if freshness_limit_seconds is not None else self._TTL[timeframe]
        )
        # A disconnected PRICE stream makes the market state unknown, not closed.
        # Only an explicitly observed closed state may use the closed-session
        # last-candle exception; active and unknown sessions must match the
        # latest expected completed M5 boundary.
        require_expected_match = timeframe == Timeframe.M5 and market_open is not False
        evaluation = evaluate_freshness(
            latest, expected, limit_seconds, market_open,
            "NOT_NEEDED", False, now=now,
            require_expected_match=require_expected_match,
            candle_duration_seconds=self._SOURCE[timeframe][1],
        )
        if timeframe == Timeframe.M5 and not evaluation.data_fresh:
            key = (symbol, expected, latest)
            if key not in self._chart_freshness_logs:
                self._chart_freshness_logs.add(key)
                lag = (
                    max(0.0, (expected - latest).total_seconds())
                    if expected is not None and latest is not None else "unknown"
                )
                LOG.info(
                    "IG_CHART_FRESHNESS | symbol=%s | expected=%s | latest=%s | "
                    "fresh=false | lag_seconds=%s | reason=%s",
                    symbol,
                    expected.isoformat() if expected is not None else "unknown",
                    latest.isoformat() if latest is not None else "unknown",
                    lag,
                    evaluation.reason,
                )
        return {
            **evaluation.metadata(),
            "authoritative_data_fresh": evaluation.data_fresh,
            "usable_for_analysis": evaluation.data_fresh,
            "require_expected_match": require_expected_match,
            "source": "IG_CANONICAL_CHART",
        }

    def execution_quality(self, snapshot, *, allow_http: bool = True) -> ExecutionQuality:
        now = datetime.now(UTC)
        ages = [(now - series.latest.timestamp).total_seconds() for series in snapshot.series.values()]
        fresh = bool(ages) and min(ages) <= 3600
        notes: list[str] = []
        dealing_status = self.stream.dealing_status(snapshot.symbol)
        if (
            dealing_status
            and dealing_status.get("price_connected")
            and dealing_status.get("dealing_flag") != "UNKNOWN"
            and not dealing_status.get("new_entry_allowed")
        ):
            return _dlg_blocked_execution(
                snapshot, fresh, str(dealing_status.get("dealing_flag")),
            )
        stream_quote = self.stream.reference(snapshot.symbol, now=now)
        if stream_quote is not None:
            bid = float(stream_quote["bid"])
            ask = float(stream_quote["offer"])
            midpoint = float(stream_quote["mid"])
            spread = ask - bid
            spread_bps = spread / midpoint * 10_000
            maximum = float(os.getenv("MAX_SPREAD_BPS", "8"))
            spread_ok = spread_bps <= maximum
            LOG.info(
                "IG_STREAM_REFERENCE | symbol=%s | bid=%s | offer=%s | mid=%s | age_seconds=%s",
                snapshot.symbol, bid, ask, midpoint, stream_quote["age_seconds"],
            )
            return ExecutionQuality(
                min(100, round(60 + (20 if fresh else 0) + (20 if spread_ok else 0))),
                spread_ok, fresh, tuple(notes), midpoint,
                "IG streaming canlı bid/ask orta fiyatı", bid, ask, spread_bps,
                "ig_stream", spread, stream_quote["timestamp"], None,
                bool(stream_quote.get("new_entry_allowed")),
                bool(stream_quote.get("delayed_price")),
                str(stream_quote.get("dealing_flag") or "UNKNOWN"),
            )
        if not allow_http:
            return self._canonical_m5_execution(snapshot.symbol, now=now) or _candle_execution(
                snapshot, fresh, "IG",
            )
        market = self.discover_market(snapshot.symbol)
        if market is None:
            canonical_quality = self._canonical_m5_execution(snapshot.symbol, now=now)
            if canonical_quality is not None:
                return canonical_quality
            failure = self.discovery_failure_reason(snapshot.symbol) or "IG_MARKET_NOT_FOUND"
            category = {
                "IG_AUTH_FAILED": "IG_AUTH_UNAVAILABLE",
                "IG_RATE_LIMITED": "IG_RATE_LIMITED",
                "IG_MARKET_NOT_FOUND": "IG_UNSUPPORTED_EPIC",
            }.get(failure, "IG_UNKNOWN_ERROR")
            raise IGUnavailable(
                f"{category} | symbol={snapshot.symbol}",
                category=category, error_code=failure,
            )
        try:
            # Version 4 exposes delayTime and an unambiguous UTC epoch in the
            # market snapshot.  Those fields are mandatory for the final
            # fail-closed execution gate.
            payload = self._request("GET", f"/markets/{quote(market.ig_epic, safe='')}", version="4")
        except IGUnavailable as exc:
            if exc.category == "IG_MARKET_CLOSED":
                return _market_closed_execution(snapshot, fresh, "IG")
            canonical_quality = self._canonical_m5_execution(snapshot.symbol, now=now)
            if canonical_quality is not None:
                return canonical_quality
            raise
        snap = payload.get("snapshot") if isinstance(payload.get("snapshot"), Mapping) else {}
        market_status = str(snap.get("marketStatus") or "").upper()
        if market_status in {"CLOSED", "OFFLINE", "SUSPENDED"}:
            return _market_closed_execution(snapshot, fresh, "IG")
        ladder=snap.get("priceLadder") or ()
        top=ladder[0] if isinstance(ladder,(list,tuple)) and ladder and isinstance(ladder[0],Mapping) else {}
        bid = _number(snap.get("bid",top.get("bid")))
        ask = _number(snap.get("offer", snap.get("ask",top.get("ask"))))
        if bid is None or ask is None or bid <= 0 or ask < bid:
            canonical_quality = self._canonical_m5_execution(snapshot.symbol, now=now)
            if canonical_quality is not None:
                return canonical_quality
            raise IGUnavailable(
                f"IG_QUOTE_UNAVAILABLE | symbol={snapshot.symbol}",
                category="IG_QUOTE_UNAVAILABLE", http_status=200,
                error_code="IG_INVALID_QUOTE", provider_message="Bid/ask is missing or invalid.",
            )
        midpoint = (bid + ask) / 2
        spread = ask - bid
        spread_bps = spread / midpoint * 10_000
        maximum = float(os.getenv("MAX_SPREAD_BPS", "8"))
        spread_ok = spread_bps <= maximum
        if not spread_ok:
            notes.append(f"Güncel spread {spread_bps:.2f} bps ve {maximum:.2f} bps sınırını aşıyor.")
        quote_timestamp = _quote_timestamp(snap)
        instrument = payload.get("instrument") if isinstance(payload.get("instrument"), Mapping) else {}
        delay_time = _number(snap.get("delayTime"))
        if delay_time is None:
            # Compatibility with a small number of older/mock adapters; the
            # official v4 field is snapshot.delayTime.
            delay_time = _number(instrument.get("delayTime"))
        delayed_price = None if delay_time is None else delay_time > 0
        score = min(100, round(60 + (20 if fresh else 0) + (20 if spread_ok else 0)))
        LOG.info(
            "IG_QUOTE | symbol=%s | bid=%s | ask=%s | midpoint=%s | status=SUCCESS",
            snapshot.symbol, bid, ask, midpoint,
        )
        market_open = market_status in {"TRADEABLE", "DEAL_NO_EDIT"}
        if not market_open:
            notes.append(
                f"IG piyasa durumu {market_status or 'UNKNOWN'}; yeni giriş doğrulanamadı."
            )
        return ExecutionQuality(
            score, spread_ok, fresh, tuple(notes), midpoint, "IG canlı bid/ask orta fiyatı",
            bid, ask, spread_bps, "IG", spread, quote_timestamp, None, market_open,
            delayed_price, market_status or "UNKNOWN",
        )

    def _canonical_m5_execution(
        self, symbol: str, *, now: datetime | None = None,
    ) -> ExecutionQuality | None:
        now = (now or datetime.now(UTC)).astimezone(UTC)
        candles = self.candle_store.completed_candles(
            symbol, Timeframe.M5, 1, sources=IG_CANONICAL_SOURCES,
        )
        if not candles:
            return None
        candle = candles[-1]
        dealing_status = self.stream.dealing_status(symbol)
        market_open = (
            bool(dealing_status.get("market_active"))
            if dealing_status and dealing_status.get("price_connected") else None
        )
        expected = _latest_completed_boundary(now, 300)
        latest = candle.timestamp.astimezone(UTC)
        if market_open is not False and latest < expected:
            key = (symbol, expected, latest)
            if key not in self._chart_freshness_logs:
                self._chart_freshness_logs.add(key)
                LOG.info(
                    "IG_CHART_FRESHNESS | symbol=%s | expected=%s | latest=%s | "
                    "fresh=false | lag_seconds=%s | reason=MISSING_EXPECTED_COMPLETED_M5",
                    symbol, expected.isoformat(), latest.isoformat(),
                    max(0.0, (expected - latest).total_seconds()),
                )
            return None
        if not _canonical_is_fresh(candle, Timeframe.M5, now=now):
            return None
        LOG.info(
            "IG_CANONICAL_REFERENCE | symbol=%s | timeframe=M5 | timestamp=%s | status=FRESH",
            symbol, candle.timestamp.isoformat(),
        )
        return ExecutionQuality(
            70, None, True, (), candle.close,
            "IG canonical tamamlanmış M5 kapanışı", provider="IG",
        )

    def reset_scan_metrics(self) -> None:
        self._metrics = self._empty_metrics()
        with self._historical_state.lock:
            self._historical_recovery_probe_used = False
        self._historical_skip_logs = set()
        self._historical_symbols_affected = set()
        self._chart_freshness_logs = set()

    def scan_metrics(self) -> Mapping[str, object]:
        stream_summary = self.stream.summary()
        return {
            **self._metrics,
            "historical_symbols_affected": tuple(sorted(self._historical_symbols_affected)),
            **self.historical_status(),
            "ig_stream_ticks": stream_summary["ticks_received"],
            "ig_stream_subscriptions": stream_summary["subscriptions"],
            "ig_stream_connected": stream_summary["connected"],
            "ig_stream_reconnects": stream_summary["reconnects"],
            "ig_stream_stale_symbols": stream_summary["stale_symbols"],
        }

    def stream_statuses(self):
        return self.stream.statuses()

    def canonical_warmup_status(self):
        target = _env_int("IG_COMMODITY_BOOTSTRAP_POINTS_PER_TF", 260)
        symbols = _IG_STREAM_SYMBOLS
        timeframes = tuple(self._SOURCE)
        all_coverage = self.candle_store.coverage(
            symbols, timeframes, sources=IG_CANONICAL_SOURCES,
        )
        result = []
        for symbol in symbols:
            coverage = {
                timeframe: all_coverage[(symbol, timeframe)]
                for timeframe in timeframes
            }
            result.append({
                "symbol": symbol, "target": target, "coverage": coverage,
                "ready": all(value >= target for value in coverage.values()),
            })
        return tuple(result)

    def shutdown(self) -> None:
        self.stream.stop()

    def historical_status(self) -> Mapping[str, object]:
        with self._historical_state.lock:
            remaining = max(0.0, self._historical_circuit_until - time.monotonic())
            return {
                "historical_circuit_open": bool(self._historical_circuit_reason and remaining > 0),
                "historical_circuit_reason": self._historical_circuit_reason or "NONE",
                "historical_circuit_seconds_remaining": round(remaining, 1),
            }

    def _historical_network_permitted(self, symbol: str, timeframe: Timeframe) -> bool:
        with self._historical_state.lock:
            if not self._historical_circuit_reason:
                return True
            if time.monotonic() < self._historical_circuit_until or self._historical_recovery_probe_used:
                self._metrics["historical_skips"] += 1
                self._historical_symbols_affected.add(symbol)
                key = (symbol, timeframe)
                if len(self._historical_skip_logs) < 5 and key not in self._historical_skip_logs:
                    self._historical_skip_logs.add(key)
                    LOG.info(
                        "IG_HISTORICAL_CIRCUIT_SKIP | symbol=%s | timeframe=%s | "
                        "reason=ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED",
                        symbol, timeframe.value,
                    )
                return False
            self._historical_recovery_probe_used = True
            return True

    def _bootstrap_network_permitted(self, planned_points: int, *, gap_repair: bool = False) -> bool:
        maximum = _env_int("IG_COMMODITY_BOOTSTRAP_MAX_POINTS", 8000)
        reserve = _env_int("IG_HISTORICAL_RESERVE_POINTS", 1500)
        allowance_raw = os.getenv("IG_HISTORICAL_ALLOWANCE_REMAINING", "").strip()
        allowance = int(allowance_raw) if allowance_raw.isdigit() else None
        allowed = planned_points if gap_repair else maximum - self._bootstrap_points_planned
        if allowance is not None:
            allowed = min(allowed, max(0, allowance - reserve))
        LOG.info(
            "IG_BOOTSTRAP_BUDGET | planned_points=%s | allowance_remaining=%s | "
            "reserve_points=%s | allowed_points=%s",
            (self._bootstrap_points_planned if gap_repair else self._bootstrap_points_planned + planned_points),
            allowance if allowance is not None else "unknown", reserve, max(0, allowed),
        )
        return planned_points <= max(0, allowed)

    def _open_historical_circuit(self) -> None:
        seconds = max(1, int(os.getenv("IG_HISTORICAL_CIRCUIT_SECONDS", "1800")))
        with self._historical_state.lock:
            already_open = (
                self._historical_circuit_reason == "ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED"
                and time.monotonic() < self._historical_circuit_until
            )
            self._historical_circuit_reason = "ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED"
            self._historical_circuit_until = time.monotonic() + seconds
            self._historical_recovery_probe_used = True
        if not already_open:
            LOG.warning(
                "IG_HISTORICAL_CIRCUIT_OPEN | "
                "reason=ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED | cooldown_seconds=%s",
                seconds,
            )

    def _recover_historical_circuit(self) -> None:
        with self._historical_state.lock:
            if not self._historical_circuit_reason:
                return
            self._historical_circuit_reason = None
            self._historical_circuit_until = 0.0
            self._historical_recovery_probe_used = False
        LOG.info("IG_HISTORICAL_CIRCUIT_RECOVERED | reason=SUCCESSFUL_FETCH")

    def _check_read_budget(self):
        """Reserve REST headroom for live quotes; streaming needs no REST budget."""
        if os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED","false").lower()!="true":return
        current=time.monotonic()
        with self._rest_call_lock:
            self._rest_call_times=[t for t in self._rest_call_times if current-t<60]
            retry=max(0.0,self._rest_retry_until-current)
            if len(self._rest_call_times)>=20:
                retry=max(retry,60-(current-self._rest_call_times[0]))
            if retry>0:
                if current-self._rest_budget_last_log>=60:
                    self._rest_budget_last_log=current
                    LOG.info("IG_REST_BUDGET_WAIT | maximum_per_minute=20 | retry_seconds=%.1f | session_preserved=true",retry)
                raise IGRateLimited("IG_LOCAL_READ_BUDGET_WAIT",error_code="LOCAL_READ_ONLY_RATE_BUDGET")
            self._rest_call_times.append(current)

    def _request(
        self, method: str, path: str, *, version: str, params: Mapping[str, object] | None = None,
        reauthenticate: bool = True,
    ) -> Mapping[str, object]:
        self._check_read_budget()
        if not self.authenticate():
            raise IGUnavailable("IG_AUTH_UNAVAILABLE", category="IG_AUTH_UNAVAILABLE")
        url = f"{self.base_url}{path}"
        if params:
            url += "?" + urlencode(params)
        request = Request(url, method=method, headers={
            "X-IG-API-KEY": self.api_key, "CST": self._cst,
            "X-SECURITY-TOKEN": self._security_token, "Version": version,
            "Accept": "application/json; charset=UTF-8",
        })
        try:
            _, payload = self._perform(request)
            return payload
        except HTTPError as exc:
            secrets = (self.api_key, self.identifier, self.password, self._cst, self._security_token)
            provider_code, provider_message = _http_error_fields(exc)
            safe_code = _safe_diagnostic(provider_code, secrets)
            safe_message = _safe_diagnostic(provider_message, secrets)
            detail = safe_code or safe_message or str(exc.reason or "unknown")
            if exc.code in {401, 403} and reauthenticate and _session_error(detail):
                self._authenticated = False
                self._metrics["reauth"] += 1
                if self.authenticate(force=True):
                    return self._request(method, path, version=version, params=params, reauthenticate=False)
            if exc.code == 429 or "allowance" in detail.lower():
                if "historical" not in detail.lower():
                    try:retry=float(exc.headers.get("Retry-After","60")) if exc.headers else 60.
                    except (TypeError,ValueError):retry=60.
                    self._rest_retry_until=time.monotonic()+max(60,min(86400,retry))
                raise IGRateLimited(
                    f"IG_RATE_LIMITED | endpoint={path} | status={exc.code}",
                    http_status=exc.code, error_code=safe_code,
                    provider_message=safe_message,
                ) from None
            category = _classify_ig_http_error(
                safe_code, safe_message, status=exc.code, endpoint=path,
            )
            raise IGUnavailable(
                f"{category} | endpoint={path} | status={exc.code} | error_code={safe_code}",
                category=category, http_status=exc.code, error_code=safe_code,
                provider_message=safe_message,
            ) from None
        except (TimeoutError, URLError) as exc:
            raise IGUnavailable(
                f"IG_UNKNOWN_ERROR | endpoint={path} | error={type(exc).__name__}",
                category="IG_UNKNOWN_ERROR", provider_message=type(exc).__name__,
            ) from None

    @staticmethod
    def _log_price_error(
        symbol: str, market: IGMarket | None, timeframe: Timeframe,
        resolution: str, exc: IGUnavailable,
    ) -> None:
        LOG.warning(
            "IG_PRICE_ERROR | symbol=%s | epic=%s | timeframe=%s | resolution=%s | "
            "http_status=%s | error_code=%s | error_message=%s | classification=%s",
            symbol, market.ig_epic if market else "unavailable", timeframe.value,
            resolution, exc.http_status if exc.http_status is not None else "unavailable",
            exc.error_code or "unavailable",
            _safe_diagnostic(exc.provider_message or str(exc), ()), exc.category,
        )

    def _perform(self, request: Request):
        self._metrics["http_requests"] += 1
        response = self._transport(request, timeout=self.timeout)
        if hasattr(response, "__enter__"):
            with response as opened:
                raw = opened.read()
                payload = json.loads(raw or b"{}")
                return _ResponseHeaders(opened.headers, _response_status(opened)), payload
        raw = response.read()
        return _ResponseHeaders(response.headers, _response_status(response)), json.loads(raw or b"{}")

    def _initialize(self) -> None:
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS ig_market_discovery (
                canonical_symbol TEXT PRIMARY KEY,ig_market_name TEXT NOT NULL,
                ig_epic TEXT NOT NULL,mt5_symbol TEXT NOT NULL,discovered_at TEXT NOT NULL)"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS ig_candle_cache (
                symbol TEXT NOT NULL,timeframe TEXT NOT NULL,candle_limit INTEGER NOT NULL,
                fetched_at TEXT NOT NULL,payload TEXT NOT NULL,
                PRIMARY KEY(symbol,timeframe,candle_limit))"""
            )

    def _read_discovery(self, symbol: str) -> IGMarket | None:
        with closing(sqlite3.connect(self.cache_path)) as connection:
            row = connection.execute(
                "SELECT canonical_symbol,ig_market_name,ig_epic,mt5_symbol FROM ig_market_discovery WHERE canonical_symbol=?",
                (symbol,),
            ).fetchone()
        return IGMarket(*row) if row else None

    def _write_discovery(self, market: IGMarket) -> None:
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """INSERT INTO ig_market_discovery
                (canonical_symbol,ig_market_name,ig_epic,mt5_symbol,discovered_at)
                VALUES(?,?,?,?,?) ON CONFLICT(canonical_symbol) DO UPDATE SET
                ig_market_name=excluded.ig_market_name,ig_epic=excluded.ig_epic,
                mt5_symbol=excluded.mt5_symbol,discovered_at=excluded.discovered_at""",
                (*asdict(market).values(), datetime.now(UTC).isoformat()),
            )

    def _write_candles(
        self, symbol: str, timeframe: Timeframe, limit: int,
        candles: Sequence[Candle], minimum_refresh_seconds: int | None,
    ) -> None:
        payload = json.dumps([{
            "timestamp": item.timestamp.isoformat(), "open": item.open, "high": item.high,
            "low": item.low, "close": item.close, "volume": item.volume,
        } for item in candles])
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                """INSERT INTO ig_candle_cache(symbol,timeframe,candle_limit,fetched_at,payload)
                VALUES(?,?,?,?,?) ON CONFLICT(symbol,timeframe,candle_limit) DO UPDATE SET
                fetched_at=excluded.fetched_at,payload=excluded.payload""",
                (symbol, timeframe.value, limit, datetime.now(UTC).isoformat(), payload),
            )


@dataclass(frozen=True)
class _ResponseHeaders:
    headers: object
    status: int


def _select_market(symbol: str, alias: str, markets: object) -> Mapping[str, object] | None:
    if not isinstance(markets, Sequence) or isinstance(markets, (str, bytes)):
        return None
    alias_words = set(alias.casefold().replace("-", " ").split())
    best: tuple[int, Mapping[str, object]] | None = None
    for item in markets:
        if not isinstance(item, Mapping) or not item.get("epic") or not item.get("instrumentName"):
            continue
        name = str(item["instrumentName"]).casefold()
        instrument_type = str(item.get("instrumentType", "")).upper()
        if not _instrument_type_matches(symbol, instrument_type):
            continue
        expiry = str(item.get("expiry") or "").upper()
        score = sum(word in name for word in alias_words) * 10
        score += 20 if expiry in {"", "-", "DFB"} else 0
        score -= 50 if any(
            marker in instrument_type
            for marker in ("OPT_", "BINARY", "SPRINT", "BUNGEE", "KNOCKOUT")
        ) else 0
        if symbol == "WTI" and not any(word in name for word in ("oil", "crude", "wti")):
            continue
        if symbol == "BRENT" and "brent" not in name and "uk oil" not in name:
            continue
        if symbol == "NATGAS" and not ("natural" in name and "gas" in name):
            continue
        if best is None or score > best[0]:
            best = (score, item)
    return best[1] if best else None


def _instrument_type_matches(symbol: str, instrument_type: str) -> bool:
    """Reject similarly named options/shares before caching an IG EPIC."""
    if any(
        marker in instrument_type
        for marker in ("OPT_", "BINARY", "SPRINT", "BUNGEE", "KNOCKOUT")
    ):
        return False
    if symbol in {"XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS"}:
        return not instrument_type or "COMMOD" in instrument_type
    if symbol in _IG_FOREX_SYMBOLS:
        return not instrument_type or any(marker in instrument_type for marker in ("CURRENC", "FX"))
    if symbol in {"BTC/USD", "ETH/USD"}:
        # IG's official instrument enum categorizes spot crypto under the
        # currencies family on accounts where a CRYPTO label is not exposed.
        return not instrument_type or any(marker in instrument_type for marker in ("CRYPTO", "CURRENC"))
    return not instrument_type or "INDIC" in instrument_type


def _source_limit(timeframe: Timeframe, limit: int) -> int:
    return limit + 2


def _canonical_is_fresh(
    candle: Candle, timeframe: Timeframe, *, now: datetime | None = None,
) -> bool:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    maximum_age = {
        Timeframe.M5: 600,
        Timeframe.M15: 1800,
        Timeframe.H1: 7200,
        Timeframe.H4: 28800,
        Timeframe.DAILY: 259200,
        Timeframe.WEEKLY: 1209600,
    }[timeframe]
    completed_at = candle.timestamp.astimezone(UTC) + timedelta(
        seconds=IGMarketDataProvider._SOURCE[timeframe][1],
    )
    return timedelta(0) <= now - completed_at <= timedelta(seconds=maximum_age)


def _latest_completed_boundary(now: datetime, seconds: int) -> datetime:
    epoch = int(now.astimezone(UTC).timestamp())
    return datetime.fromtimestamp(epoch - epoch % seconds - seconds, tz=UTC)


def _expected_sparse_close_boundary(timeframe: Timeframe, now: datetime) -> datetime:
    """Return a conservative UTC trigger; IG REST remains the bar authority."""
    now = now.astimezone(UTC)
    if timeframe == Timeframe.WEEKLY:
        current_week = (now - timedelta(days=now.weekday())).date()
        return datetime.combine(current_week - timedelta(days=7), datetime.min.time(), tzinfo=UTC)
    candidate = now.date() - timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return datetime.combine(candidate, datetime.min.time(), tzinfo=UTC)


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _parse_prices(prices: object, duration_seconds: int, now: datetime, *,
                  local_offset_minutes: int | None = 0) -> tuple[Candle, ...]:
    if not isinstance(prices, Sequence) or isinstance(prices, (str, bytes)):
        return ()
    parsed: list[Candle] = []
    for item in prices:
        if not isinstance(item, Mapping):
            continue
        if item.get("snapshotTimeUTC"):
            timestamp=_parse_timestamp(item["snapshotTimeUTC"])
        else:
            if local_offset_minutes is None:continue
            raw=str(item.get("snapshotTime") or "")
            timestamp=_parse_timestamp(raw)
            explicit_zone=raw.endswith("Z") or (len(raw)>=6 and raw[-6] in "+-" and raw[-3]==":")
            if timestamp is not None and not explicit_zone:
                timestamp-=timedelta(minutes=local_offset_minutes)
        if timestamp is None or timestamp + timedelta(seconds=duration_seconds) > now:
            continue
        values = [_price(item.get(key)) for key in ("openPrice", "highPrice", "lowPrice", "closePrice")]
        if any(value is None for value in values):
            continue
        open_, high, low, close = (float(value) for value in values)
        try:
            parsed.append(Candle(timestamp, open_, high, low, close, _number(item.get("lastTradedVolume"))))
        except ValueError:
            continue
    return tuple(sorted({item.timestamp: item for item in parsed}.values(), key=lambda item: item.timestamp))


def _price(value: object) -> float | None:
    if not isinstance(value, Mapping):
        return _number(value)
    bid, ask, traded = _number(value.get("bid")), _number(value.get("ask")), _number(value.get("lastTraded"))
    if bid is not None and ask is not None:
        return (bid + ask) / 2
    return traded if traded is not None else bid if bid is not None else ask


def _number(value: object) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _parse_timestamp(value: object) -> datetime | None:
    if not value:
        return None
    raw = str(value).strip().replace("Z", "+00:00")
    for fmt in (None, "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            parsed = datetime.fromisoformat(raw) if fmt is None else datetime.strptime(raw, fmt)
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except ValueError:
            continue
    return None


def _quote_timestamp(snapshot: Mapping[str, object]) -> datetime | None:
    epoch = _number(snapshot.get("updateTimestampUTC"))
    if epoch is not None:
        if epoch > 10_000_000_000:
            epoch /= 1000.0
        return datetime.fromtimestamp(epoch, tz=UTC)
    return _parse_timestamp(snapshot.get("updateTimeUTC"))


def _aggregate_fixed(candles: Sequence[Candle], factor: int) -> tuple[Candle, ...]:
    buckets: dict[datetime, list[Candle]] = {}
    seconds = 3600 * factor
    for candle in candles:
        epoch = int(candle.timestamp.timestamp())
        boundary = datetime.fromtimestamp(epoch - epoch % seconds, tz=UTC)
        buckets.setdefault(boundary, []).append(candle)
    return tuple(_candle_from_group(boundary, group) for boundary, group in sorted(buckets.items()) if len(group) == factor)


def _aggregate_calendar_weeks(candles: Sequence[Candle], now: datetime) -> tuple[Candle, ...]:
    current = (now - timedelta(days=now.weekday())).date()
    buckets: dict[datetime, list[Candle]] = {}
    for candle in candles:
        week = (candle.timestamp - timedelta(days=candle.timestamp.weekday())).date()
        if week >= current:
            continue
        boundary = datetime.combine(week, datetime.min.time(), tzinfo=UTC)
        buckets.setdefault(boundary, []).append(candle)
    return tuple(_candle_from_group(boundary, group) for boundary, group in sorted(buckets.items()))


def _candle_from_group(boundary: datetime, group: Sequence[Candle]) -> Candle:
    ordered = sorted(group, key=lambda item: item.timestamp)
    return Candle(
        boundary, ordered[0].open, max(item.high for item in ordered),
        min(item.low for item in ordered), ordered[-1].close,
        sum(item.volume or 0 for item in ordered),
    )


def _candle_execution(snapshot, fresh: bool, provider: str) -> ExecutionQuality:
    timeframe = next((item for item in (Timeframe.M5, Timeframe.M15, Timeframe.H1) if item in snapshot.series), None)
    reference = snapshot.get(timeframe).latest.close if timeframe else None
    source = f"{timeframe.value} kapanmış mum" if timeframe else None
    return ExecutionQuality(70, None, fresh, (), reference, source, provider=provider)


def _market_closed_execution(snapshot, fresh: bool, provider: str) -> ExecutionQuality:
    base = _candle_execution(snapshot, fresh, provider)
    return ExecutionQuality(
        30, False, fresh,
        ("IG piyasası kapalı; canlı ve uygulanabilir bir giriş fiyatı doğrulanamadı.",),
        base.reference_price, base.reference_price_source,
        provider=provider, market_open=False,
    )


def _dlg_blocked_execution(snapshot, fresh: bool, dealing_flag: str) -> ExecutionQuality:
    base = _candle_execution(snapshot, fresh, "ig_stream")
    return ExecutionQuality(
        30, False, fresh,
        (f"IG dealing durumu {dealing_flag}; yeni işlem girişi güvenli biçimde engellendi.",),
        base.reference_price, base.reference_price_source,
        provider="ig_stream", market_open=False,
    )


def _http_error_detail(exc: HTTPError) -> str:
    code, message = _http_error_fields(exc)
    return code or message or str(exc.reason or "unknown")


def _http_error_fields(exc: HTTPError) -> tuple[str, str]:
    try:
        raw = exc.read()
        if not raw:
            return "", str(exc.reason or "unknown")
        payload = json.loads(raw)
        if isinstance(payload, Mapping):
            return (
                str(payload.get("errorCode") or payload.get("code") or ""),
                str(payload.get("message") or payload.get("errorMessage") or exc.reason or ""),
            )
        return "", str(payload)
    except Exception:
        return "", str(exc.reason or "unknown")


def _response_status(response) -> int:
    status = getattr(response, "status", None)
    if status is None and hasattr(response, "getcode"):
        status = response.getcode()
    try:
        return int(status) if status is not None else 200
    except (TypeError, ValueError):
        return 200


def _provider_failure_reason(exc: Exception) -> str:
    category = getattr(exc, "category", None)
    if category:
        return str(category)
    detail = str(exc).upper()
    if isinstance(exc, IGRateLimited) or "RATE_LIMIT" in detail:
        return "IG_RATE_LIMITED"
    if "AUTH" in detail or "SESSION" in detail or "TOKEN" in detail:
        return "IG_AUTH_FAILED"
    if "MARKET_NOT_FOUND" in detail:
        return "IG_MARKET_NOT_FOUND"
    return "IG_DATA_UNAVAILABLE"


def _is_historical_allowance_error(error_code: str) -> bool:
    return error_code.strip().casefold() == (
        "error.public-api.exceeded-account-historical-data-allowance"
    )


def _classify_ig_http_error(
    error_code: str, message: str, *, status: int, endpoint: str,
) -> str:
    detail = f"{error_code} {message}".casefold()
    if status == 429 or any(token in detail for token in ("allowance", "rate limit", "too many")):
        return "IG_RATE_LIMITED"
    if status in {401, 403} and any(token in detail for token in ("security", "token", "session", "auth")):
        return "IG_AUTH_UNAVAILABLE"
    if any(token in detail for token in ("market.closed", "market is closed", "market closed")):
        return "IG_MARKET_CLOSED"
    if "/prices/" in endpoint and any(token in detail for token in (
        "resolution", "interval", "unsupported timeframe", "invalid timeframe",
    )):
        return "IG_UNSUPPORTED_RESOLUTION"
    if any(token in detail for token in (
        "instrument not found", "epic not found", "invalid epic", "market not found",
    )):
        return "IG_UNSUPPORTED_EPIC"
    if "/prices/" in endpoint:
        return "IG_HISTORICAL_UNAVAILABLE"
    if endpoint.startswith("/markets/"):
        return "IG_QUOTE_UNAVAILABLE"
    return "IG_UNKNOWN_ERROR"


def _safe_diagnostic(value: object, secrets: Sequence[str]) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ")
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text[:300]


def _session_error(detail: str) -> bool:
    lowered = detail.casefold()
    return any(token in lowered for token in ("token", "session", "security.client"))
