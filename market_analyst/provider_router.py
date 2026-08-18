"""Central asset-to-provider routing for the V2 market-data runtime."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping

from .ig_provider import IGMarketDataProvider, IGRateLimited, IGUnavailable
from .market_data import MarketDataUnavailable, TwelveDataV2Provider
from .models import Timeframe
from .yfinance_provider import YFINANCE_COMMODITY_PROXIES, YFINANCE_SYMBOLS, YFinanceProvider


LOG = logging.getLogger("market_analyst.provider_router")


@dataclass(frozen=True)
class TwelveDataInstrument:
    api_symbol: str | None
    instrument_type: str = "commodity"
    exchange: str = "Commodity Aggregate"
    weekly_source: str = "native"
    supported_intervals: tuple[str, ...] = ("1week", "1day", "4h", "1h", "15min", "5min")
    catalogue_status: str = "available"


_RESAMPLED_INTERVALS = ("1day->1week", "1day", "4h", "1h", "15min", "5min")
TWELVEDATA_INSTRUMENTS = {
    "XAU/USD": TwelveDataInstrument("XAU/USD"),
    # The catalogue symbol is valid. Production's first native 1week request
    # returned 404, so Weekly is deterministically built from supported daily
    # candles while all requested intraday intervals remain native.
    "XAG/USD": TwelveDataInstrument("XAG/USD", weekly_source="daily_resampled", supported_intervals=_RESAMPLED_INTERVALS),
    "WTI": TwelveDataInstrument("WTI"),
    "BRENT": TwelveDataInstrument("XBR/USD", weekly_source="daily_resampled", supported_intervals=_RESAMPLED_INTERVALS),
}
TWELVEDATA_SYMBOLS = {
    symbol: instrument.api_symbol
    for symbol, instrument in TWELVEDATA_INSTRUMENTS.items()
    if instrument.api_symbol is not None
}
TWELVEDATA_ASSETS = frozenset(TWELVEDATA_INSTRUMENTS)
IG_COMMODITY_ASSETS = frozenset(YFINANCE_COMMODITY_PROXIES)


class HybridMarketDataProvider:
    """One provider interface; routing knowledge never leaks into analyzers."""

    def __init__(
        self,
        twelve_data: TwelveDataV2Provider | None = None,
        yfinance: YFinanceProvider | None = None,
        ig: IGMarketDataProvider | None = None,
        *,
        state_dir: str | Path | None = None,
    ) -> None:
        root = Path(state_dir) if state_dir is not None else None
        self.twelve_data = twelve_data or TwelveDataV2Provider(cache_path=(root / "twelvedata_cache.sqlite3") if root else None)
        self.yfinance = yfinance or YFinanceProvider(cache_path=(root / "yfinance_cache.sqlite3") if root else None)
        self.ig = ig or IGMarketDataProvider(cache_path=(root / "ig_market_data.sqlite3") if root else None)
        self._routes: dict[str, object] = {}
        self._started = False
        self._route_logs: set[str] = set()
        self._fallback_logs: set[tuple[str, str, str]] = set()
        self._effective_sources: dict[tuple[str, object], str] = {}
        self._pre_analysis_refresh: dict[tuple[str, object], str] = {}
        self._pre_analysis_expected: dict[tuple[str, object], object] = {}
        self._ig_historical_fallbacks = {"twelvedata": 0, "yfinance": 0}

    def startup(self) -> None:
        if self._started:
            return
        self._started = True
        self.ig.startup()

    def provider_for(self, symbol: str):
        if symbol in self._routes:
            return self._routes[symbol]
        fallback_reason = None
        if symbol in IG_COMMODITY_ASSETS:
            if not self.ig.configured:
                fallback_reason = "IG_NOT_CONFIGURED"
            else:
                try:
                    if self.ig.discover_market(symbol) is not None:
                        return self._select_route(symbol, self.ig, "DISCOVERY_FOUND")
                    fallback_reason = (
                        self.ig.discovery_failure_reason(symbol)
                        if hasattr(self.ig, "discovery_failure_reason") else None
                    ) or ("IG_AUTH_FAILED" if not self.ig.authenticated else "IG_MARKET_NOT_FOUND")
                except IGRateLimited:
                    fallback_reason = "IG_RATE_LIMITED"
                except IGUnavailable as exc:
                    fallback_reason = _ig_failure_reason(exc)
        if symbol in TWELVEDATA_ASSETS:
            return self._select_route(
                symbol, self.twelve_data, fallback_reason or "TWELVEDATA_CATALOGUE_ROUTE",
                fallback_reason=fallback_reason,
            )
        if symbol in YFINANCE_SYMBOLS or symbol in YFINANCE_COMMODITY_PROXIES:
            return self._select_route(
                symbol, self.yfinance, fallback_reason or "YFINANCE_CATALOGUE_ROUTE",
                fallback_reason=fallback_reason,
            )
        raise ValueError(f"No market-data provider route exists for {symbol!r}.")

    def provider_name(self, symbol: str) -> str:
        provider = self.provider_for(symbol)
        return "ig" if provider is self.ig else "twelvedata" if provider is self.twelve_data else "yfinance"

    @staticmethod
    def _twelvedata_symbol(symbol: str) -> str:
        instrument = TWELVEDATA_INSTRUMENTS[symbol]
        if instrument.api_symbol is None:
            raise MarketDataUnavailable(
                f"TWELVEDATA_SYMBOL_NOT_FOUND | asset={symbol} | "
                "validated_catalog=/commodities | no Natural Gas commodity symbol is listed"
            )
        return instrument.api_symbol

    def get_completed_candles(self, symbol, timeframe, limit, **kwargs):
        provider = self.provider_for(symbol)
        provider_symbol = self._twelvedata_symbol(symbol) if provider is self.twelve_data else symbol
        try:
            candles = provider.get_completed_candles(provider_symbol, timeframe, limit, **kwargs)
            self._effective_sources[(symbol, timeframe)] = self._provider_label(provider)
            return candles
        except MarketDataUnavailable as exc:
            if provider is self.twelve_data and _is_twelvedata_plan_restriction(exc):
                return self._fallback_candles(
                    symbol, timeframe, limit, reason="TWELVEDATA_PLAN_RESTRICTION",
                    excluded_provider=self.twelve_data, source_provider=self.twelve_data,
                    **kwargs,
                )
            if provider is not self.ig:
                raise
            return self._fallback_candles(
                symbol, timeframe, limit, reason=_ig_failure_reason(exc), **kwargs,
            )

    def cached_candles(self, symbol, timeframe, limit, **kwargs):
        provider = self.provider_for(symbol)
        provider_symbol = self._twelvedata_symbol(symbol) if provider is self.twelve_data else symbol
        candles = provider.cached_candles(provider_symbol, timeframe, limit, **kwargs)
        if candles is not None or provider is not self.ig:
            return candles
        for fallback, fallback_symbol in self._fallbacks(symbol):
            candles = fallback.cached_candles(fallback_symbol, timeframe, limit, **kwargs)
            if candles is not None:
                return candles
        return None

    def cache_fetched_at(self, symbol, timeframe, limit):
        provider = self.provider_for(symbol)
        effective = self._effective_sources.get((symbol, timeframe))
        if effective:
            provider = self._provider_for_label(effective)
        provider_symbol = self._twelvedata_symbol(symbol) if provider is self.twelve_data else symbol
        fetched_at = provider.cache_fetched_at(provider_symbol, timeframe, limit)
        if fetched_at is not None or provider is not self.ig:
            return fetched_at
        for fallback, fallback_symbol in self._fallbacks(symbol):
            fetched_at = fallback.cache_fetched_at(fallback_symbol, timeframe, limit)
            if fetched_at is not None:
                return fetched_at
        return None

    def effective_provider_name(self, symbol: str, timeframe=None) -> str:
        if timeframe is not None:
            effective = self._effective_sources.get((symbol, timeframe))
            if effective:
                return effective
        values = {
            value for (candidate, _), value in self._effective_sources.items()
            if candidate == symbol
        }
        if len(values) == 1:
            return next(iter(values))
        if values:
            return "mixed:" + "+".join(sorted(values))
        return self.provider_name(symbol)

    def freshness_metadata(self, symbol, timeframe, limit, *, freshness_limit_seconds=None):
        effective = self.effective_provider_name(symbol, timeframe)
        provider = self._provider_for_label(effective) if not effective.startswith("mixed:") else self.provider_for(symbol)
        if hasattr(provider, "freshness_metadata"):
            metadata = dict(provider.freshness_metadata(
                symbol, timeframe, limit,
                freshness_limit_seconds=freshness_limit_seconds,
            ))
        else:
            metadata = {}
        metadata["primary_provider"] = self.provider_name(symbol)
        metadata["effective_provider"] = effective
        pre_analysis = self._pre_analysis_refresh.get((symbol, timeframe))
        if pre_analysis is not None:
            metadata["expected_latest_completed_candle"] = self._pre_analysis_expected.get((symbol, timeframe))
            metadata["refresh_result"] = pre_analysis
            metadata["refresh_attempted"] = pre_analysis != "SKIPPED_CIRCUIT"
            metadata["cache_used"] = pre_analysis != "SUCCESS"
        return metadata

    def execution_quality(self, snapshot, **kwargs):
        provider = self.provider_for(snapshot.symbol)
        if provider is self.twelve_data:
            effective = self.effective_provider_name(snapshot.symbol)
            if effective == "yfinance":
                return self.yfinance.execution_quality(snapshot, **kwargs)
            kwargs["provider_symbol"] = self._twelvedata_symbol(snapshot.symbol)
        try:
            quality = provider.execution_quality(snapshot, **kwargs)
            if provider is self.ig and kwargs.get("allow_http") is False:
                effective = self.effective_provider_name(snapshot.symbol)
                if effective and not effective.startswith("mixed:") and effective != "ig":
                    quality = replace(quality, provider=effective)
            return quality
        except MarketDataUnavailable as exc:
            if provider is not self.ig:
                raise
            for fallback, _ in self._fallbacks(snapshot.symbol):
                try:
                    self._log_fallback(
                        snapshot.symbol, fallback, _ig_failure_reason(exc),
                    )
                    fallback_kwargs = dict(kwargs)
                    if fallback is self.twelve_data:
                        fallback_kwargs["provider_symbol"] = self._twelvedata_symbol(snapshot.symbol)
                    return fallback.execution_quality(snapshot, **fallback_kwargs)
                except MarketDataUnavailable:
                    continue
            raise

    def record_analyzer_rows(self, symbol: str, count: int) -> None:
        provider = self.provider_for(symbol)
        if hasattr(provider, "record_analyzer_rows"):
            provider.record_analyzer_rows(count)

    def macro_observation(self, symbol):
        return self.provider_for(symbol).macro_observation(symbol)

    def prepare_scan(self, refresh_policies) -> None:
        """Batch-refresh Yahoo routes while leaving TwelveData budget/routing untouched."""
        yahoo_policies = {
            symbol: policy for symbol, policy in refresh_policies.items()
            if self.provider_for(symbol) is self.yfinance
        }
        self.yfinance.prepare_scan(yahoo_policies)
        self.yfinance.prepare_macro_scan(("DXY", "US10Y", "VIX"))

    def refresh_m5(self, symbols, expected, *, limit: int = 260):
        """Refresh only M5 through the established route/fallback chain."""
        requested: set[str] = set()
        updated: set[str] = set()
        failed: set[str] = set()
        yahoo_symbols = tuple(
            symbol for symbol in symbols if self.provider_for(symbol) is self.yfinance
        )
        yahoo_result = self.yfinance.prepare_m5_refresh(
            yahoo_symbols, expected, limit=limit,
        )
        requested.update(yahoo_result["requested"])
        updated.update(yahoo_result["updated"])
        failed.update(yahoo_result["failed"])
        for symbol in yahoo_result["requested"]:
            result = "SUCCESS" if symbol in updated else self.yfinance._scan_refresh.get(
                (symbol, Timeframe.M5), "UNAVAILABLE",
            )
            if result == "SUCCESS" and symbol not in updated:
                result = "PRE_ANALYSIS_REFRESH_FAILED"
            self._record_pre_analysis_refresh(symbol, expected, result)

        for symbol in symbols:
            primary = self.provider_for(symbol)
            if primary is self.yfinance:
                continue
            requested.add(symbol)
            if self._refresh_non_yahoo_m5(symbol, primary, expected, limit):
                updated.add(symbol)
            else:
                failed.add(symbol)
        return {
            "requested": tuple(sorted(requested)),
            "updated": tuple(sorted(updated)),
            "failed": tuple(sorted(failed)),
        }

    def _refresh_non_yahoo_m5(self, symbol, primary, expected, limit: int) -> bool:
        candidates = [primary]
        if primary is self.ig and symbol in TWELVEDATA_ASSETS:
            candidates.append(self.twelve_data)
        if symbol in YFINANCE_COMMODITY_PROXIES:
            candidates.append(self.yfinance)
        failure_reason = "PRE_ANALYSIS_REFRESH_FAILED"
        for candidate in candidates:
            if (
                candidate is self.twelve_data
                and hasattr(candidate, "plan_restriction_active")
                and candidate.plan_restriction_active(self._twelvedata_symbol(symbol)) is True
            ):
                candidate.log_plan_restriction_skip(
                    self._twelvedata_symbol(symbol), Timeframe.M5.value,
                )
                failure_reason = "PLAN_RESTRICTION"
                continue
            try:
                if primary is self.ig and candidate is not self.ig:
                    self._ig_historical_fallbacks[self._provider_label(candidate)] += 1
                if candidate is self.yfinance:
                    result = self.yfinance.prepare_m5_refresh(
                        (symbol,), expected, limit=limit,
                    )
                    if symbol not in result["updated"]:
                        failure_reason = self.yfinance._scan_refresh.get(
                            (symbol, Timeframe.M5), "UNAVAILABLE",
                        )
                        if failure_reason == "SUCCESS":
                            failure_reason = "PRE_ANALYSIS_REFRESH_FAILED"
                        continue
                    candles = self.yfinance.cached_candles(
                        symbol, Timeframe.M5, limit, allow_stale=True,
                    )
                elif candidate is self.twelve_data:
                    candles = candidate.get_completed_candles(
                        self._twelvedata_symbol(symbol), Timeframe.M5, limit,
                        minimum_refresh_seconds=0, force_refresh=True,
                    )
                else:
                    candles = candidate.get_completed_candles(
                        symbol, Timeframe.M5, limit, minimum_refresh_seconds=0,
                    )
                if candles and candles[-1].timestamp >= expected:
                    self._effective_sources[(symbol, Timeframe.M5)] = self._provider_label(candidate)
                    self._record_pre_analysis_refresh(symbol, expected, "SUCCESS")
                    return True
                failure_reason = "UNAVAILABLE"
            except MarketDataUnavailable as exc:
                failure_reason = (
                    "SKIPPED_CIRCUIT" if "CIRCUIT" in str(exc).upper()
                    else "RATE_LIMITED" if "RATE_LIMIT" in str(exc).upper()
                    else "UNAVAILABLE"
                )
            if candidate is not candidates[-1]:
                next_provider = candidates[candidates.index(candidate) + 1]
                self._log_fallback(
                    symbol, next_provider, failure_reason,
                    source_provider=candidate,
                )
        self._record_pre_analysis_refresh(symbol, expected, failure_reason)
        return False

    def _record_pre_analysis_refresh(self, symbol, expected, result: str) -> None:
        key = (symbol, Timeframe.M5)
        self._pre_analysis_refresh[key] = result
        self._pre_analysis_expected[key] = expected

    def reset_scan_metrics(self) -> None:
        self.twelve_data.reset_scan_metrics()
        self.yfinance.reset_scan_metrics()
        self.ig.reset_scan_metrics()
        self._effective_sources = {}
        self._pre_analysis_refresh = {}
        self._pre_analysis_expected = {}
        self._ig_historical_fallbacks = {"twelvedata": 0, "yfinance": 0}

    def scan_metrics(self) -> Mapping[str, object]:
        td = self.twelve_data.scan_metrics()
        yf = self.yfinance.scan_metrics()
        ig = self.ig.scan_metrics()
        return {
            **td,
            "ig_http_requests": ig["http_requests"],
            "ig_cache_hits": ig["cache_hits"],
            "ig_cache_misses": ig["cache_misses"],
            "ig_reauth": ig["reauth"],
            "ig_historical_requests": ig.get("historical_requests", 0),
            "ig_historical_skips": ig.get("historical_skips", 0),
            "ig_historical_403": ig.get("historical_403", 0),
            "ig_historical_circuit_open": ig.get("historical_circuit_open", False),
            "ig_historical_circuit_reason": ig.get("historical_circuit_reason", "NONE"),
            "ig_historical_circuit_seconds_remaining": ig.get("historical_circuit_seconds_remaining", 0),
            "ig_historical_symbols_affected": ig.get("historical_symbols_affected", ()),
            "ig_fallback_twelvedata": self._ig_historical_fallbacks["twelvedata"],
            "ig_fallback_yfinance": self._ig_historical_fallbacks["yfinance"],
            "yfinance_downloads": yf["downloads"],
            "yfinance_batches": yf["batches"],
            "yfinance_batch_size": yf["batch_size"],
            "yfinance_max_workers": yf["max_workers"],
            "yfinance_max_batch_tickers": yf["max_batch_tickers"],
            "yfinance_cache_hits": yf["cache_hits"],
            "yfinance_cache_misses": yf["cache_misses"],
            "yfinance_raw_rows": yf["raw_rows"],
            "yfinance_market_missing_removed": yf["market_missing_removed"],
            "yfinance_invalid_dropped": yf["invalid_dropped"],
            "yfinance_repaired": yf["repaired"],
            "yfinance_cleaned_valid_rows": yf["cleaned_valid_rows"],
            "yfinance_rows_cached": yf["rows_cached"],
            "yfinance_max_rows_cached": yf["max_rows_cached"],
            "yfinance_rows_passed_to_analyzer": yf["rows_passed_to_analyzer"],
            "yfinance_max_rows_per_analyzer_series": yf["max_rows_per_analyzer_series"],
            "yfinance_cold_start_seconds": yf["cold_start_seconds"],
            "yfinance_weekly_seconds": yf["yfinance_weekly_seconds"],
            "yfinance_daily_seconds": yf["yfinance_daily_seconds"],
            "yfinance_h1_seconds": yf["yfinance_h1_seconds"],
            "yfinance_m15_seconds": yf["yfinance_m15_seconds"],
            "yfinance_m5_seconds": yf["yfinance_m5_seconds"],
        }

    def budget_snapshot(self):
        return self.twelve_data.budget_snapshot()

    def _fallbacks(self, symbol: str):
        fallbacks = []
        if symbol in TWELVEDATA_ASSETS:
            fallbacks.append((self.twelve_data, self._twelvedata_symbol(symbol)))
        if symbol in YFINANCE_COMMODITY_PROXIES:
            fallbacks.append((self.yfinance, symbol))
        return tuple(fallbacks)

    def _fallback_candles(
        self, symbol, timeframe, limit, *, reason, excluded_provider=None,
        source_provider=None, **kwargs,
    ):
        failures = []
        for provider, provider_symbol in self._fallbacks(symbol):
            if provider is excluded_provider:
                continue
            if (
                provider is self.twelve_data
                and hasattr(provider, "plan_restriction_active")
                and provider.plan_restriction_active(provider_symbol) is True
            ):
                provider.log_plan_restriction_skip(provider_symbol, timeframe.value)
                failures.append(
                    f"TWELVEDATA_PLAN_RESTRICTION_ACTIVE | symbol={provider_symbol} | timeframe={timeframe.value}"
                )
                continue
            try:
                self._log_fallback(
                    symbol, provider, reason, source_provider=source_provider,
                )
                if source_provider is None or source_provider is self.ig:
                    self._ig_historical_fallbacks[self._provider_label(provider)] += 1
                candles = provider.get_completed_candles(provider_symbol, timeframe, limit, **kwargs)
                self._effective_sources[(symbol, timeframe)] = self._provider_label(provider)
                return candles
            except MarketDataUnavailable as exc:
                failures.append(str(exc))
        raise MarketDataUnavailable(
            f"ALL_MARKET_DATA_PROVIDERS_UNAVAILABLE | symbol={symbol} | detail={' || '.join(failures)}"
        )

    def _select_route(self, symbol: str, provider, reason: str, *, fallback_reason: str | None = None):
        self._routes[symbol] = provider
        if symbol in IG_COMMODITY_ASSETS and symbol not in self._route_logs:
            self._route_logs.add(symbol)
            LOG.info(
                "MARKET_DATA_ROUTE | symbol=%s | primary=%s | reason=%s",
                symbol, self._provider_label(provider), reason,
            )
        if fallback_reason and provider is not self.ig:
            self._log_fallback(symbol, provider, fallback_reason)
        return provider

    def _log_fallback(self, symbol: str, provider, reason: str, *, source_provider=None) -> None:
        destination = self._provider_label(provider)
        source = self._provider_label(source_provider or self.ig)
        key = (symbol, destination, reason)
        if key in self._fallback_logs:
            return
        self._fallback_logs.add(key)
        LOG.warning(
            "MARKET_DATA_FALLBACK | symbol=%s | from=%s | to=%s | reason=%s",
            symbol, source, destination, reason,
        )

    def _provider_label(self, provider) -> str:
        return "ig" if provider is self.ig else "twelvedata" if provider is self.twelve_data else "yfinance"

    def _provider_for_label(self, label: str):
        return self.ig if label == "ig" else self.twelve_data if label == "twelvedata" else self.yfinance


def _ig_failure_reason(exc: Exception) -> str:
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


def _is_twelvedata_plan_restriction(exc: Exception) -> bool:
    return "TWELVEDATA_PLAN_RESTRICTION" in str(exc).upper()
