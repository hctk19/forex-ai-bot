"""Closed-candle market structure, pivot zones, and liquidity-sweep evidence."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Sequence

from .models import Candle, PriceZone, Timeframe


class StructureBias(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"
    INSUFFICIENT_DATA = "insufficient_data"


class LiquiditySweep(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NONE = "none"


@dataclass(frozen=True)
class SwingPoint:
    index: int
    price: float
    kind: str


@dataclass(frozen=True)
class MarketStructureAnalysis:
    timeframe: Timeframe
    bias: StructureBias
    swing_highs: Sequence[SwingPoint]
    swing_lows: Sequence[SwingPoint]
    zones: Sequence[PriceZone]
    liquidity_sweep: LiquiditySweep
    rationale: Sequence[str]


def analyze_market_structure(
    candles: Sequence[Candle],
    timeframe: Timeframe,
    *,
    swing_window: int = 2,
    liquidity_lookback: int = 10,
) -> MarketStructureAnalysis:
    """Return descriptive price-structure evidence from completed candles only.

    A swing requires confirmation from candles on both sides.  This deliberately
    trades speed for reliability and avoids labeling the still-forming last
    candle as a pivot.
    """

    minimum = swing_window * 2 + 3
    if len(candles) < minimum:
        return MarketStructureAnalysis(
            timeframe=timeframe,
            bias=StructureBias.INSUFFICIENT_DATA,
            swing_highs=(),
            swing_lows=(),
            zones=(),
            liquidity_sweep=LiquiditySweep.NONE,
            rationale=(f"En az {minimum} kapanmış mum gerekir; mevcut mum sayısı {len(candles)}.",),
        )

    swing_highs, swing_lows = _find_swings(candles, swing_window)
    bias, structure_reason = _structure_bias(swing_highs, swing_lows)
    sweep, sweep_reason = _liquidity_sweep(candles, liquidity_lookback)
    zones = _pivot_zones(candles, timeframe, swing_highs, swing_lows)
    rationale = (structure_reason,) + ((sweep_reason,) if sweep_reason else ())

    return MarketStructureAnalysis(
        timeframe=timeframe,
        bias=bias,
        swing_highs=tuple(swing_highs),
        swing_lows=tuple(swing_lows),
        zones=tuple(zones),
        liquidity_sweep=sweep,
        rationale=rationale,
    )


def _find_swings(candles: Sequence[Candle], window: int) -> tuple[list[SwingPoint], list[SwingPoint]]:
    highs: list[SwingPoint] = []
    lows: list[SwingPoint] = []
    for index in range(window, len(candles) - window):
        left = candles[index - window:index]
        right = candles[index + 1:index + window + 1]
        current = candles[index]
        if current.high > max(candle.high for candle in left) and current.high > max(candle.high for candle in right):
            highs.append(SwingPoint(index=index, price=current.high, kind="high"))
        if current.low < min(candle.low for candle in left) and current.low < min(candle.low for candle in right):
            lows.append(SwingPoint(index=index, price=current.low, kind="low"))
    return highs, lows


def _structure_bias(highs: Sequence[SwingPoint], lows: Sequence[SwingPoint]) -> tuple[StructureBias, str]:
    if len(highs) < 2 or len(lows) < 2:
        return StructureBias.NEUTRAL, "Yüksek tepe/düşük dip yapısı için yeterli teyitli swing çifti yok."

    higher_highs = highs[-1].price > highs[-2].price
    higher_lows = lows[-1].price > lows[-2].price
    lower_highs = highs[-1].price < highs[-2].price
    lower_lows = lows[-1].price < lows[-2].price
    if higher_highs and higher_lows:
        return StructureBias.BULLISH, "Daha yüksek tepe ve daha yüksek dip yapısı teyit edildi."
    if lower_highs and lower_lows:
        return StructureBias.BEARISH, "Daha düşük tepe ve daha düşük dip yapısı teyit edildi."
    return StructureBias.NEUTRAL, "Swing tepe ve dipleri karışık; yönsel yapı teyit edilmedi."


def _liquidity_sweep(candles: Sequence[Candle], lookback: int) -> tuple[LiquiditySweep, str | None]:
    if len(candles) < 3:
        return LiquiditySweep.NONE, None
    last = candles[-1]
    prior = candles[max(0, len(candles) - lookback - 1):-1]
    prior_low = min(candle.low for candle in prior)
    prior_high = max(candle.high for candle in prior)
    if last.low < prior_low and last.close > prior_low:
        return LiquiditySweep.BULLISH, "Son mum önceki satış tarafı likiditesini süpürdü ve yeniden üzerinde kapandı."
    if last.high > prior_high and last.close < prior_high:
        return LiquiditySweep.BEARISH, "Son mum önceki alış tarafı likiditesini süpürdü ve yeniden altında kapandı."
    return LiquiditySweep.NONE, None


def _pivot_zones(
    candles: Sequence[Candle],
    timeframe: Timeframe,
    highs: Sequence[SwingPoint],
    lows: Sequence[SwingPoint],
) -> list[PriceZone]:
    range_buffer = _average_range(candles[-14:]) * 0.15
    zones: list[PriceZone] = []
    for point in highs[-3:]:
        zones.append(
            PriceZone(
                label="Pivot direnç",
                lower=point.price - range_buffer,
                upper=point.price + range_buffer,
                timeframe=timeframe,
                kind="resistance",
                strength=65,
                rationale="Teyitli swing tepesi; olası direnç/likidite bölgesi olarak değerlendirilir.",
            )
        )
    for point in lows[-3:]:
        zones.append(
            PriceZone(
                label="Pivot destek",
                lower=point.price - range_buffer,
                upper=point.price + range_buffer,
                timeframe=timeframe,
                kind="support",
                strength=65,
                rationale="Teyitli swing dibi; olası destek/likidite bölgesi olarak değerlendirilir.",
            )
        )
    zones.extend(_role_reversal_zones(
        candles, timeframe, highs[-3:], lows[-3:], range_buffer,
    ))
    return zones


def _role_reversal_zones(
    candles: Sequence[Candle], timeframe: Timeframe,
    highs: Sequence[SwingPoint], lows: Sequence[SwingPoint],
    range_buffer: float,
) -> list[PriceZone]:
    """Promote only confirmed breakout-and-retest pivots to entry structure.

    A pivot does not change role merely because price wicked through it. Two
    completed closes beyond the zone, followed by a separate completed retest
    that holds on the breakout side, are required. The retest must also be
    recent so an old broken level cannot become a stale intraday stop.
    """

    latest_close = candles[-1].close
    result: list[PriceZone] = []
    for point in highs:
        lower, upper = point.price - range_buffer, point.price + range_buffer
        if latest_close <= upper:
            continue
        retest = _confirmed_retest(
            candles, point.index, lower, upper, breakout_side="above",
        )
        if retest:
            result.append(PriceZone(
                label="Kırılmış pivot retest desteği",
                lower=lower,
                upper=upper,
                timeframe=timeframe,
                kind="support",
                strength=75,
                rationale=(
                    "İki kapanışla kırılan swing tepesi, ayrı ve yakın tarihli "
                    "kapanmış mum retestinde destek olarak korundu."
                ),
            ))
    for point in lows:
        lower, upper = point.price - range_buffer, point.price + range_buffer
        if latest_close >= lower:
            continue
        retest = _confirmed_retest(
            candles, point.index, lower, upper, breakout_side="below",
        )
        if retest:
            result.append(PriceZone(
                label="Kırılmış pivot retest direnci",
                lower=lower,
                upper=upper,
                timeframe=timeframe,
                kind="resistance",
                strength=75,
                rationale=(
                    "İki kapanışla kırılan swing dibi, ayrı ve yakın tarihli "
                    "kapanmış mum retestinde direnç olarak korundu."
                ),
            ))
    return result


def _confirmed_retest(
    candles: Sequence[Candle], pivot_index: int, lower: float, upper: float,
    *, breakout_side: str, retest_lookback: int = 12,
) -> bool:
    closes = [candle.close for candle in candles]
    breakout_end = None
    for index in range(pivot_index + 2, len(candles)):
        pair = closes[index - 1:index + 1]
        beyond = (
            all(close > upper for close in pair)
            if breakout_side == "above"
            else all(close < lower for close in pair)
        )
        if beyond:
            breakout_end = index
            break
    if breakout_end is None or breakout_end >= len(candles) - 1:
        return False
    first_retest = max(breakout_end + 1, len(candles) - retest_lookback)
    for candle in candles[first_retest:]:
        overlaps = candle.low <= upper and candle.high >= lower
        held = candle.close > upper if breakout_side == "above" else candle.close < lower
        if overlaps and held:
            return True
    return False


def _average_range(candles: Sequence[Candle]) -> float:
    return sum(candle.high - candle.low for candle in candles) / len(candles)
