"""Central asset-to-provider routing for the V2 market-data runtime."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .market_data import MarketDataUnavailable, TwelveDataV2Provider
from .yfinance_provider import YFINANCE_SYMBOLS, YFinanceProvider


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
    # Twelve Data's daily-updated /commodities catalogue contains no Natural
    # Gas commodity symbol. Keep the asset in the 52-asset scan, but fail it
    # before HTTP instead of repeatedly requesting the invalid XNG/USD alias.
    "NATGAS": TwelveDataInstrument(None, weekly_source="unavailable", supported_intervals=(), catalogue_status="not_listed"),
    "COPPER": TwelveDataInstrument("HG1"),
    "PLATINUM": TwelveDataInstrument("XPT/USD", weekly_source="daily_resampled", supported_intervals=_RESAMPLED_INTERVALS),
    "PALLADIUM": TwelveDataInstrument("XPD/USD", weekly_source="daily_resampled", supported_intervals=_RESAMPLED_INTERVALS),
}
TWELVEDATA_SYMBOLS = {
    symbol: instrument.api_symbol
    for symbol, instrument in TWELVEDATA_INSTRUMENTS.items()
    if instrument.api_symbol is not None
}
TWELVEDATA_ASSETS = frozenset(TWELVEDATA_INSTRUMENTS)


class HybridMarketDataProvider:
    """One provider interface; routing knowledge never leaks into analyzers."""

    def __init__(
        self,
        twelve_data: TwelveDataV2Provider | None = None,
        yfinance: YFinanceProvider | None = None,
        *,
        state_dir: str | Path | None = None,
    ) -> None:
        root = Path(state_dir) if state_dir is not None else None
        self.twelve_data = twelve_data or TwelveDataV2Provider(cache_path=(root / "twelvedata_cache.sqlite3") if root else None)
        self.yfinance = yfinance or YFinanceProvider(cache_path=(root / "yfinance_cache.sqlite3") if root else None)

    def provider_for(self, symbol: str):
        if symbol in TWELVEDATA_ASSETS:
            return self.twelve_data
        if symbol in YFINANCE_SYMBOLS:
            return self.yfinance
        raise ValueError(f"No market-data provider route exists for {symbol!r}.")

    def provider_name(self, symbol: str) -> str:
        return "twelvedata" if self.provider_for(symbol) is self.twelve_data else "yfinance"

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
        return provider.get_completed_candles(provider_symbol, timeframe, limit, **kwargs)

    def cached_candles(self, symbol, timeframe, limit, **kwargs):
        provider = self.provider_for(symbol)
        provider_symbol = self._twelvedata_symbol(symbol) if provider is self.twelve_data else symbol
        return provider.cached_candles(provider_symbol, timeframe, limit, **kwargs)

    def cache_fetched_at(self, symbol, timeframe, limit):
        provider = self.provider_for(symbol)
        provider_symbol = self._twelvedata_symbol(symbol) if provider is self.twelve_data else symbol
        return provider.cache_fetched_at(provider_symbol, timeframe, limit)

    def execution_quality(self, snapshot, **kwargs):
        provider = self.provider_for(snapshot.symbol)
        if provider is self.twelve_data:
            kwargs["provider_symbol"] = self._twelvedata_symbol(snapshot.symbol)
        return provider.execution_quality(snapshot, **kwargs)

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

    def reset_scan_metrics(self) -> None:
        self.twelve_data.reset_scan_metrics()
        self.yfinance.reset_scan_metrics()

    def scan_metrics(self) -> Mapping[str, int]:
        td = self.twelve_data.scan_metrics()
        yf = self.yfinance.scan_metrics()
        return {
            **td,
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
