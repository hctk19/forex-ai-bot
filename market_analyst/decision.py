"""Quality gates and explainable BUY/SELL/WAIT/NO_TRADE decisions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Sequence

from .context import ContextAssessment
from .market_regime import RegimeAssessment
from .market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias
from .models import AnalysisReason, ConfidenceBreakdown, Decision, MarketAnalysis, PriceZone, TradeIdea
from .multi_timeframe import AlignmentState, MultiTimeframeTrend, TrendDirection
from .news_macro import Direction, NewsMacroContext


@dataclass(frozen=True)
class ExecutionQuality:
    score: int
    spread_is_acceptable: bool
    data_is_fresh: bool
    notes: Sequence[str] = ()

    def __post_init__(self) -> None:
        if not 0 <= self.score <= 100:
            raise ValueError("Execution score must be in the range 0..100.")


def decide(
    *,
    symbol: str,
    created_at: datetime,
    price: float,
    trend: MultiTimeframeTrend,
    structure: MarketStructureAnalysis,
    regime: RegimeAssessment,
    context: ContextAssessment,
    execution: ExecutionQuality,
    news_macro: NewsMacroContext | None = None,
) -> MarketAnalysis:
    """Make one recommendation after explicit quality gates, never an order."""

    breakdown = _confidence(trend, structure, context, execution)
    reasons_for, reasons_against = _reasons(trend, structure, regime, context, execution)
    if context.has_high_impact_event:
        return _no_trade(symbol, created_at, breakdown, regime, reasons_against, "High-impact event risk is inside the configured window.")
    if not execution.spread_is_acceptable or not execution.data_is_fresh or execution.score < 45:
        return _no_trade(symbol, created_at, breakdown, regime, reasons_against, "Execution quality is insufficient for a reliable manual entry.")
    if trend.state in {AlignmentState.MIXED, AlignmentState.INSUFFICIENT_DATA}:
        return _wait(symbol, created_at, breakdown, regime, reasons_for, reasons_against, "Wait for multi-timeframe trend alignment.")
    if regime.regime.value in {"compression", "manipulation", "unknown"}:
        return _wait(symbol, created_at, breakdown, regime, reasons_for, reasons_against, "Wait for a confirmed close and structure confirmation.")
    direction = _direction(trend, structure)
    if direction is None:
        return _wait(symbol, created_at, breakdown, regime, reasons_for, reasons_against, "Trend and market structure do not provide a directional edge.")
    news_direction, news_strength = _news_macro_direction(news_macro)
    technical_direction = Direction.BULLISH if direction == TrendDirection.BULLISH else Direction.BEARISH
    if news_macro and any(event.is_high_impact for event in news_macro.related_calendar_events):
        return _no_trade(symbol, created_at, breakdown, regime, reasons_against, "News/macro intelligence reports active high-impact calendar risk.")
    if news_direction not in {Direction.NEUTRAL, Direction.UNKNOWN, technical_direction} and news_strength >= 35:
        reasons_against.append(AnalysisReason("news_macro", news_macro.narrative, -news_strength, "NewsMacroIntelligence"))
        return _wait(symbol, created_at, breakdown, regime, reasons_for, reasons_against, "News/macro evidence materially conflicts with the technical direction.")
    if news_macro and "WAIT is preferable" in news_macro.narrative:
        reasons_against.append(AnalysisReason("news_macro", news_macro.narrative, -30, "NewsMacroIntelligence"))
        return _wait(symbol, created_at, breakdown, regime, reasons_for, reasons_against, news_macro.narrative)
    if news_direction == technical_direction and news_strength:
        reasons_for.append(AnalysisReason("news_macro", news_macro.narrative, min(100, news_strength), "NewsMacroIntelligence"))
    idea = _trade_idea(direction, price, structure.zones)
    if idea is None:
        return _wait(symbol, created_at, breakdown, regime, reasons_for, reasons_against, "No defensible support/resistance level is available for invalidation.")
    decision = Decision.BUY if direction == TrendDirection.BULLISH else Decision.SELL
    confidence = _overall_confidence(breakdown, regime.confidence)
    return MarketAnalysis(
        asset=symbol, created_at=created_at, decision=decision, confidence=confidence,
        regime=regime.regime, confidence_breakdown=breakdown,
        summary=f"{decision.value} is supported by aligned closed-candle trend, structure, and quality gates.",
        reasons_for=tuple(reasons_for), reasons_against=tuple(reasons_against),
        invalidation_conditions=("Price closes beyond the stated invalidation level on the analysis timeframe.",),
        zones=tuple(structure.zones), trade_idea=idea, data_quality_notes=tuple(execution.notes),
    )


def _news_macro_direction(context: NewsMacroContext | None) -> tuple[Direction, int]:
    if context is None:
        return Direction.UNKNOWN, 0
    evidence = (*context.event_impacts, *context.macro_evidence)
    bullish = sum(item.strength for item in evidence if item.direction == Direction.BULLISH)
    bearish = sum(item.strength for item in evidence if item.direction == Direction.BEARISH)
    if bullish == bearish:
        return Direction.NEUTRAL, 0
    total = max(1, len(evidence))
    return (Direction.BULLISH if bullish > bearish else Direction.BEARISH), min(100, round(abs(bullish - bearish) / total))


def _confidence(trend, structure, context, execution) -> ConfidenceBreakdown:
    technical = 80 if structure.bias != StructureBias.NEUTRAL else 45
    if structure.liquidity_sweep != LiquiditySweep.NONE:
        technical = min(95, technical + 10)
    liquidity = 85 if structure.liquidity_sweep != LiquiditySweep.NONE else 55
    trend_score = trend.alignment_score if trend.state not in {AlignmentState.MIXED, AlignmentState.INSUFFICIENT_DATA} else 35
    return ConfidenceBreakdown(technical, context.macro_score, context.news_score, liquidity, trend_score, execution.score)


def _reasons(trend, structure, regime, context, execution):
    positive = [AnalysisReason("trend", reason, 20, "multi_timeframe") for reason in trend.rationale]
    positive += [AnalysisReason("structure", reason, 15, "market_structure") for reason in structure.rationale]
    negative = [AnalysisReason("regime", reason, -15, "market_regime") for reason in regime.rationale if regime.regime.value in {"news_driven", "compression", "manipulation", "unknown"}]
    negative += [AnalysisReason("context", reason, -25, "context") for reason in context.rationale if "high-impact" in reason]
    negative += [AnalysisReason("execution", note, -20, "execution") for note in execution.notes]
    return positive, negative


def _direction(trend, structure):
    if trend.direction == TrendDirection.BULLISH and structure.bias == StructureBias.BULLISH:
        return TrendDirection.BULLISH
    if trend.direction == TrendDirection.BEARISH and structure.bias == StructureBias.BEARISH:
        return TrendDirection.BEARISH
    return None


def _trade_idea(direction: TrendDirection, price: float, zones: Sequence[PriceZone]) -> TradeIdea | None:
    supports = [zone for zone in zones if zone.kind == "support" and zone.lower < price]
    resistances = [zone for zone in zones if zone.kind == "resistance" and zone.upper > price]
    if direction == TrendDirection.BULLISH and supports:
        support = max(supports, key=lambda zone: zone.upper)
        risk = max(price - support.lower, price * 0.001)
        target = min((zone.lower for zone in resistances), default=price + risk * 2)
        return TradeIdea(price, price, support.lower, (target,), "Manual entry only after confirmation at the stated level.")
    if direction == TrendDirection.BEARISH and resistances:
        resistance = min(resistances, key=lambda zone: zone.lower)
        risk = max(resistance.upper - price, price * 0.001)
        target = max((zone.upper for zone in supports), default=price - risk * 2)
        return TradeIdea(price, price, resistance.upper, (target,), "Manual entry only after confirmation at the stated level.")
    return None


def _overall_confidence(breakdown: ConfidenceBreakdown, regime_score: int) -> int:
    values = list(breakdown.as_dict().values()) + [regime_score]
    return max(0, min(100, round(sum(values) / len(values))))


def _wait(symbol, created_at, breakdown, regime, positive, negative, condition):
    return MarketAnalysis(symbol, created_at, Decision.WAIT, _overall_confidence(breakdown, regime.confidence), regime.regime, breakdown, f"WAIT: {condition}", tuple(positive), tuple(negative), waiting_conditions=(condition,), data_quality_notes=())


def _no_trade(symbol, created_at, breakdown, regime, negative, condition):
    return MarketAnalysis(symbol, created_at, Decision.NO_TRADE, _overall_confidence(breakdown, regime.confidence), regime.regime, breakdown, f"NO TRADE: {condition}", reasons_against=tuple(negative), invalidation_conditions=(condition,), data_quality_notes=())
