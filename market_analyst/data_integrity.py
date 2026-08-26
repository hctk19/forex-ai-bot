"""Fail-closed cross-timeframe price-family checks.

The analyzer must never combine broker point prices (for example 8,074) with
another provider's currency prices (for example 80.74). Trend calculations can
look plausible across both families while zones, stops and targets become
dangerously meaningless.
"""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
import os
from statistics import median
from typing import Mapping

from .market_data import CandleSeries, MultiTimeframeData
from .models import Candle


# IG's chart stream does not use one universal commodity display unit.  The
# production epics currently used by this project publish silver and both oil
# contracts in hundredths, and natural gas in thousandths.  XAU is already in
# the analytical currency family.  Scale inference is deliberately restricted
# to these observed contract-unit conversions; an arbitrary numerical fit must
# never be allowed to rewrite market prices.
IG_COMMODITY_PRICE_SCALES: Mapping[str, tuple[float, ...]] = {
    "XAU/USD": (1.0,),
    "XAG/USD": (1.0, 0.01),
    "WTI": (1.0, 0.01),
    "BRENT": (1.0, 0.01),
    "NATGAS": (1.0, 0.001),
}


@dataclass(frozen=True)
class PriceFamilyAssessment:
    passed: bool
    latest_prices: Mapping[str, float]
    providers: Mapping[str, str]
    max_ratio: float | None
    allowed_ratio: float
    blockers: tuple[str, ...]

    def as_context(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "latest_prices": dict(self.latest_prices),
            "providers": dict(self.providers),
            "max_ratio": self.max_ratio,
            "allowed_ratio": self.allowed_ratio,
            "blockers": self.blockers,
        }


@dataclass(frozen=True)
class CommodityPriceNormalization:
    """One auditable, scan-local conversion into the analytical price family."""

    data: MultiTimeframeData
    applied: bool
    anchor_price: float | None
    anchor_providers: tuple[str, ...]
    raw_latest_prices: Mapping[str, float]
    normalized_latest_prices: Mapping[str, float]
    scales: Mapping[str, float]
    blockers: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.blockers


def normalize_commodity_price_family(
    data: MultiTimeframeData,
) -> CommodityPriceNormalization:
    """Normalize IG point-denominated candles against trusted analytical data.

    The conversion happens only in the immutable scan snapshot.  Broker-native
    rows remain untouched in persistent storage.  A conversion is authorized
    only when all of the following are true:

    * the original snapshot fails the cross-timeframe family check;
    * a yfinance/TwelveData completed-candle anchor exists;
    * the symbol's explicit IG scale allow-list contains the selected factor;
    * the converted latest close is close to the robust anchor; and
    * the complete converted snapshot passes the normal family check.

    Already coherent snapshots (notably XAU/USD) are passed through unchanged.
    """

    original = assess_price_family_coherence(data)
    raw_prices = {
        timeframe.value: float(series.latest.close)
        for timeframe, series in data.series.items()
    }
    identity_scales = {timeframe.value: 1.0 for timeframe in data.series}
    if original.passed:
        return CommodityPriceNormalization(
            data, False, None, (), raw_prices, raw_prices,
            identity_scales, (),
        )

    allowed_scales = IG_COMMODITY_PRICE_SCALES.get(data.symbol)
    if allowed_scales is None:
        return CommodityPriceNormalization(
            data, False, None, (), raw_prices, raw_prices,
            identity_scales, ("PRICE_SCALE_SYMBOL_NOT_ALLOWLISTED",),
        )

    anchors = tuple(
        float(series.latest.close)
        for series in data.series.values()
        if _trusted_analytical_provider(series.provider)
        and isfinite(float(series.latest.close))
        and float(series.latest.close) > 0
    )
    anchor_providers = tuple(sorted({
        str(series.provider)
        for series in data.series.values()
        if _trusted_analytical_provider(series.provider)
    }))
    if not anchors:
        return CommodityPriceNormalization(
            data, False, None, anchor_providers, raw_prices, raw_prices,
            identity_scales, ("PRICE_FAMILY_ANCHOR_UNAVAILABLE",),
        )

    anchor = float(median(anchors))
    maximum_error = _maximum_scale_error()
    normalized_series: dict[object, CandleSeries] = {}
    scales: dict[str, float] = {}
    blockers: list[str] = []
    for timeframe, series in data.series.items():
        scale = 1.0
        if _ig_provider(series.provider):
            inferred = infer_ig_commodity_price_scale(
                data.symbol, float(series.latest.close), anchor,
                maximum_relative_error=maximum_error,
            )
            if inferred is None:
                blockers.append(
                    f"PRICE_SCALE_UNRESOLVED:{timeframe.value} raw={series.latest.close} "
                    f"anchor={anchor:.8g}"
                )
            else:
                scale = inferred
        scales[timeframe.value] = scale
        normalized_series[timeframe] = (
            _scale_series(series, scale) if scale != 1.0 else series
        )

    if blockers:
        return CommodityPriceNormalization(
            data, False, anchor, anchor_providers, raw_prices, raw_prices,
            scales, tuple(blockers),
        )

    normalized = MultiTimeframeData(
        data.symbol, normalized_series, data.fetched_at,
    )
    normalized_prices = {
        timeframe.value: float(series.latest.close)
        for timeframe, series in normalized.series.items()
    }
    final = assess_price_family_coherence(normalized)
    if not final.passed:
        return CommodityPriceNormalization(
            data, False, anchor, anchor_providers, raw_prices,
            normalized_prices, scales,
            tuple(("NORMALIZED_" + item) for item in final.blockers),
        )
    return CommodityPriceNormalization(
        normalized, any(scale != 1.0 for scale in scales.values()),
        anchor, anchor_providers, raw_prices, normalized_prices, scales, (),
    )


def infer_ig_commodity_price_scale(
    symbol: str,
    raw_price: float,
    anchor_price: float,
    *,
    maximum_relative_error: float | None = None,
) -> float | None:
    """Return one allow-listed IG conversion factor or ``None`` fail-closed."""

    if (
        not isfinite(raw_price) or raw_price <= 0
        or not isfinite(anchor_price) or anchor_price <= 0
    ):
        return None
    candidates = IG_COMMODITY_PRICE_SCALES.get(symbol)
    if not candidates:
        return None
    tolerance = (
        _maximum_scale_error()
        if maximum_relative_error is None else maximum_relative_error
    )
    scale, error = min(
        (
            (candidate, abs(raw_price * candidate - anchor_price) / anchor_price)
            for candidate in candidates
        ),
        key=lambda item: item[1],
    )
    return float(scale) if error <= tolerance else None


def _maximum_scale_error() -> float:
    try:
        configured = float(os.getenv(
            "COMMODITY_PRICE_SCALE_MAX_RELATIVE_ERROR", "0.20",
        ))
    except ValueError:
        configured = 0.20
    return min(0.35, max(0.02, configured))


def _trusted_analytical_provider(provider: str) -> bool:
    normalized = str(provider).strip().casefold()
    return "yfinance" in normalized or "twelvedata" in normalized


def _ig_provider(provider: str) -> bool:
    return "ig" in str(provider).strip().casefold()


def _scale_series(series: CandleSeries, scale: float) -> CandleSeries:
    candles = tuple(
        Candle(
            candle.timestamp,
            candle.open * scale,
            candle.high * scale,
            candle.low * scale,
            candle.close * scale,
            candle.volume,
        )
        for candle in series.candles
    )
    return CandleSeries(
        series.symbol, series.timeframe, candles,
        series.provider, series.fetched_at,
    )


def assess_price_family_coherence(data: MultiTimeframeData) -> PriceFamilyAssessment:
    """Compare latest completed closes across timeframes without rescaling.

    A four-times tolerance is intentionally generous: ordinary contract basis,
    gaps and older weekly closes remain accepted. Unit-family errors observed
    in production are roughly 100x or 1,000x and therefore fail closed.
    """

    try:
        configured = float(os.getenv("COMMODITY_MAX_PRICE_FAMILY_RATIO", "4.0"))
    except ValueError:
        configured = 4.0
    allowed_ratio = max(1.05, configured)
    latest_prices: dict[str, float] = {}
    providers: dict[str, str] = {}
    blockers: list[str] = []
    for timeframe, series in data.series.items():
        value = float(series.latest.close)
        if not isfinite(value) or value <= 0:
            blockers.append(
                f"INVALID_LATEST_PRICE:{timeframe.value} latest close is not finite and positive"
            )
            continue
        latest_prices[timeframe.value] = value
        providers[timeframe.value] = str(series.provider)
    max_ratio = None
    if latest_prices:
        low = min(latest_prices.values())
        high = max(latest_prices.values())
        max_ratio = high / low
        if max_ratio > allowed_ratio:
            blockers.append(
                "PRICE_FAMILY_SCALE_MISMATCH: latest completed closes span "
                f"{max_ratio:.2f}x across timeframes; allowed {allowed_ratio:.2f}x"
            )
    else:
        blockers.append("PRICE_FAMILY_UNAVAILABLE: no valid latest completed close")
    return PriceFamilyAssessment(
        not blockers, latest_prices, providers, max_ratio, allowed_ratio,
        tuple(blockers),
    )
