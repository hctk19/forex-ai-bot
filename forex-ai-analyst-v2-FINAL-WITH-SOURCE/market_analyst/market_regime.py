"""Conservative market-regime classification for the V2 analyst."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias
from .models import Candle, MarketRegime
from .multi_timeframe import AlignmentState, MultiTimeframeTrend, TrendDirection


@dataclass(frozen=True)
class RegimeAssessment:
    regime: MarketRegime
    confidence: int
    rationale: Sequence[str]


def classify_market_regime(
    candles: Sequence[Candle],
    trend: MultiTimeframeTrend,
    structure: MarketStructureAnalysis,
    *,
    high_impact_news_window: bool = False,
) -> RegimeAssessment:
    """Classify market behaviour without inventing certainty from sparse data.

    The high-impact-news gate intentionally takes precedence.  A technically
    trending market is still ``NEWS_DRIVEN`` when an imminent release can make
    normal technical behaviour unreliable.
    """

    if high_impact_news_window:
        return RegimeAssessment(
            regime=MarketRegime.NEWS_DRIVEN,
            confidence=90,
            rationale=("A high-impact event is inside the configured risk window.", "Technical setups require separate post-event confirmation."),
        )
    if len(candles) < 30:
        return RegimeAssessment(
            regime=MarketRegime.UNKNOWN,
            confidence=0,
            rationale=("At least 30 closed candles are required for volatility-regime analysis.",),
        )

    ranges = [candle.high - candle.low for candle in candles]
    baseline_range = sum(ranges[-30:-5]) / 25
    recent_range = sum(ranges[-5:]) / 5
    last = candles[-1]
    prior_high = max(candle.high for candle in candles[-21:-1])
    prior_low = min(candle.low for candle in candles[-21:-1])

    if structure.liquidity_sweep != LiquiditySweep.NONE and trend.state == AlignmentState.MIXED:
        return RegimeAssessment(
            regime=MarketRegime.MANIPULATION,
            confidence=70,
            rationale=("A liquidity sweep occurred while higher timeframes conflict.", "Wait for a confirmed structure shift before treating the move as directional."),
        )
    if recent_range < baseline_range * 0.65:
        return RegimeAssessment(
            regime=MarketRegime.COMPRESSION,
            confidence=_ratio_confidence(baseline_range, recent_range),
            rationale=("Recent volatility is materially below its 30-candle baseline.", "Treat any early breakout as unconfirmed until it closes and retests."),
        )
    if last.close > prior_high or last.close < prior_low:
        return RegimeAssessment(
            regime=MarketRegime.BREAKOUT,
            confidence=75,
            rationale=("The latest close is outside the previous 20-candle range.", "Require follow-through or a retest; a breakout is not automatically a trade."),
        )
    if recent_range > baseline_range * 1.6:
        return RegimeAssessment(
            regime=MarketRegime.EXPANSION,
            confidence=_ratio_confidence(recent_range, baseline_range),
            rationale=("Recent volatility is materially above its 30-candle baseline.", "Execution risk and false-breakout risk are elevated."),
        )
    if _is_aligned_structure(trend, structure):
        return RegimeAssessment(
            regime=MarketRegime.STRONG_TREND,
            confidence=min(95, max(70, trend.alignment_score)),
            rationale=("Multi-timeframe trend and confirmed swing structure point in the same direction.",),
        )
    if trend.direction in {TrendDirection.BULLISH, TrendDirection.BEARISH}:
        return RegimeAssessment(
            regime=MarketRegime.WEAK_TREND,
            confidence=min(69, max(45, trend.alignment_score)),
            rationale=("Directional trend evidence exists, but swing structure is not fully aligned.",),
        )
    if structure.bias == StructureBias.NEUTRAL:
        return RegimeAssessment(
            regime=MarketRegime.RANGE,
            confidence=60,
            rationale=("Neither multi-timeframe trend nor swing structure has established a directional edge.",),
        )
    return RegimeAssessment(
        regime=MarketRegime.UNKNOWN,
        confidence=25,
        rationale=("The available technical evidence does not justify a confident regime label.",),
    )


def _is_aligned_structure(trend: MultiTimeframeTrend, structure: MarketStructureAnalysis) -> bool:
    return (
        (trend.state == AlignmentState.ALIGNED_BULLISH and structure.bias == StructureBias.BULLISH)
        or (trend.state == AlignmentState.ALIGNED_BEARISH and structure.bias == StructureBias.BEARISH)
    )


def _ratio_confidence(numerator: float, denominator: float) -> int:
    if denominator <= 0:
        return 0
    return min(95, max(0, round(abs(numerator / denominator - 1) * 100)))
