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
from typing import Mapping

from .market_data import MultiTimeframeData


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
