"""Multi-evidence quality gates and explainable manual-trading decisions."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from math import isfinite
import os
import logging
from typing import Mapping, Sequence

from .assets import AssetClass, AssetProfile
from .context import ContextAssessment
from .contextual_evidence import CorrelationAssessment, SessionAssessment
from .market_regime import RegimeAssessment
from .market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias
from .models import (
    AnalysisReason, ConfidenceBreakdown, Decision, MarketAnalysis, MarketRegime,
    PriceZone, SetupQuality, Timeframe, WaitSeverity,
)
from .multi_timeframe import (
    AlignmentState, MultiTimeframeTrend, TrendDirection, _TIMEFRAME_WEIGHTS,
)
from .news_macro import Direction, NewsMacroContext
from .price_action import PriceActionAssessment
from .technical_evidence import AdxState, EvidenceDirection, TechnicalAssessment
from .trade_plan import build_trade_plan
from .execution_distance import EXECUTION_DISTANCE_CODE, assess_execution_distance
from .volatility import VolatilityAssessment


LOG = logging.getLogger("market_analyst.decision")


class SpreadState(str, Enum):
    ACCEPTABLE = "acceptable"
    UNACCEPTABLE = "unacceptable"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ExecutionQuality:
    score: int
    spread_is_acceptable: bool | None
    data_is_fresh: bool
    notes: Sequence[str] = ()
    reference_price: float | None = None
    reference_price_source: str | None = None
    bid: float | None = None
    ask: float | None = None
    spread_bps: float | None = None
    provider: str | None = None
    spread: float | None = None
    quote_timestamp: datetime | None = None
    proxy_type: str | None = None
    market_open: bool | None = None
    delayed_price: bool | None = None
    dealing_flag: str | None = None

    def __post_init__(self) -> None:
        if not 0 <= self.score <= 100:
            raise ValueError("Execution score must be in the range 0..100.")
        for name in ("reference_price", "bid", "ask"):
            value = getattr(self, name)
            if value is not None and (not isfinite(value) or value <= 0):
                raise ValueError(f"Execution {name} must be finite and positive when provided.")
        if self.spread_bps is not None and (not isfinite(self.spread_bps) or self.spread_bps < 0):
            raise ValueError("Execution spread_bps must be finite and non-negative when provided.")
        if self.spread is not None and (not isfinite(self.spread) or self.spread < 0):
            raise ValueError("Execution spread must be finite and non-negative when provided.")
        if self.quote_timestamp is not None and self.quote_timestamp.tzinfo is None:
            raise ValueError("Execution quote_timestamp must include a timezone when provided.")

    @property
    def spread_state(self) -> SpreadState:
        if self.spread_is_acceptable is True:
            return SpreadState.ACCEPTABLE
        if self.spread_is_acceptable is False:
            return SpreadState.UNACCEPTABLE
        return SpreadState.UNKNOWN


class TrendPath(str, Enum):
    STRICT = "STRICT"
    PULLBACK_CONTINUATION = "PULLBACK_CONTINUATION"
    BLOCK = "BLOCK"


class ConfirmationTier(str, Enum):
    STRONG_CONFIRMATION = "STRONG_CONFIRMATION"
    NORMAL_CONFIRMATION = "NORMAL_CONFIRMATION"
    INSUFFICIENT_CONFIRMATION = "INSUFFICIENT_CONFIRMATION"
    CONFIRMATION_DATA_UNAVAILABLE = "CONFIRMATION_DATA_UNAVAILABLE"


@dataclass(frozen=True)
class ConfirmationAssessment:
    tier: ConfirmationTier
    confirmations: int
    contradictions: int
    evidence: Sequence[str]
    data_available: bool = True
    reason: str = "EVIDENCE_EVALUATED"


@dataclass(frozen=True)
class TrendPathAssessment:
    path: TrendPath
    alignment_score: int
    dominant_weight: int
    opposing_weight: int
    reason: str


_FUNNEL_GATE_FIELDS = (
    "volatility", "execution", "trend", "structure", "price_action",
    "correlation", "stop", "targets", "min_rr", "execution_distance",
    "quality",
)


def _new_gate_audit() -> dict[str, str]:
    """Create runtime-only telemetry for the gates actually reached by decide()."""
    return {name: "NOT_EVALUATED" for name in _FUNNEL_GATE_FIELDS}


def _with_gate_audit(analysis: MarketAnalysis, audit: Mapping[str, str]) -> MarketAnalysis:
    """Preserve the exact decision path without changing the recommendation."""
    context = dict(analysis.review_context)
    context["decision_gate_audit"] = dict(audit)
    return replace(analysis, review_context=context)


def _mark_trade_plan_failure(audit: dict[str, str], validation) -> None:
    """Map build_trade_plan's existing first validation failure to its real stage."""
    problems = " ".join(getattr(validation, "problems", ()) or ()).casefold()
    if "minimum risk/getiri" in problems:
        audit["stop"] = "PASS"
        audit["targets"] = "PASS"
        audit["min_rr"] = "BLOCK"
    elif "hedef" in problems or "karşıt bölge" in problems:
        audit["stop"] = "PASS"
        audit["targets"] = "BLOCK"
    elif "stop" in problems or "geçersizlik seviyesi" in problems:
        audit["stop"] = "BLOCK"


def decide(
    *, symbol: str, created_at: datetime, price: float, trend: MultiTimeframeTrend,
    structure: MarketStructureAnalysis, regime: RegimeAssessment, context: ContextAssessment,
    execution: ExecutionQuality, news_macro: NewsMacroContext | None = None,
    technical: TechnicalAssessment | None = None, price_action: PriceActionAssessment | None = None,
    volatility: VolatilityAssessment | None = None, correlation: CorrelationAssessment | None = None,
    session: SessionAssessment | None = None, profile: AssetProfile | None = None,
    entry_zones: Sequence[PriceZone] | None = None,
    planning_zones: Sequence[PriceZone] | None = None,
    setup_atr: float | None = None,
    reference_price_source: str = "H1 kapanmış mum",
    confirmed_target_breakouts: Sequence[Mapping[str, object]] = (),
) -> MarketAnalysis:
    # Kurulum yönü yalnızca mevcut trend + yapı yolundan gelir; ADX yön üretmez.
    gate_audit = _new_gate_audit()
    soft_penalties: list[str] = []
    decision_diagnostics: dict[str, object] = {}

    def finish(analysis: MarketAnalysis) -> MarketAnalysis:
        result = _with_gate_audit(analysis, gate_audit)
        review_context = dict(result.review_context)
        review_context["decision_soft_penalties"] = tuple(dict.fromkeys(soft_penalties))
        review_context.update(decision_diagnostics)
        return replace(result, review_context=review_context)

    direction = _direction(trend, structure, profile=profile)
    adx = assess_regime_adx(technical, regime, price_action, setup_direction=direction)
    confirmation = assess_confirmation(
        direction=direction, trend=trend, structure=structure, regime=regime,
        execution=execution, technical=technical, price_action=price_action,
        correlation=correlation, adx=adx,
    )
    regime_gate_result = (
        "BLOCK"
        if regime.regime in {MarketRegime.MANIPULATION, MarketRegime.UNKNOWN}
        else "PASS"
    )
    regime_gate_reason = (
        "UNSAFE_MANIPULATION_REGIME"
        if regime.regime == MarketRegime.MANIPULATION
        else "REGIME_DATA_UNAVAILABLE"
        if regime.regime == MarketRegime.UNKNOWN
        else "COMPRESSION_DEFERRED_TO_CONFIRMATION_TIER"
        if regime.regime == MarketRegime.COMPRESSION
        else "REGIME_COMPATIBLE"
    )
    decision_diagnostics.update({
        "confirmation_tier": confirmation.tier.value,
        "confirmation_count": confirmation.confirmations,
        "confirmation_contradictions": confirmation.contradictions,
        "confirmation_signals": tuple(confirmation.evidence),
        "confirmation_data_available": confirmation.data_available,
        "confirmation_reason": confirmation.reason,
        "regime_gate_regime": regime.regime.value,
        "regime_gate_adx": technical.adx if technical is not None else "unavailable",
        "regime_gate_volatility_state": (
            volatility.state if volatility is not None else "unavailable"
        ),
        "regime_gate_structure_state": structure.bias.value,
        "regime_gate_confirmation_tier": confirmation.tier.value,
        "regime_gate_hard_block_condition": "MANIPULATION_OR_UNKNOWN_REGIME",
        "regime_gate_actual": regime.regime.value,
        "regime_gate_result": regime_gate_result,
        "regime_gate_reason": regime_gate_reason,
    })
    breakdown = _confidence(
        trend, structure, context, execution, technical, price_action,
        volatility, correlation, session, adx, setup_direction=direction,
    )
    candidate_confidence = _overall_confidence(
        breakdown, regime.confidence,
        profile.confidence_weights if profile else None,
    )
    decision_diagnostics["pretrade_confidence"] = candidate_confidence
    positive, negative = _reasons(
        trend, structure, regime, context, execution, technical, price_action,
        volatility, correlation, session, adx, setup_direction=direction,
    )
    # ``NewsMacroContext.related_calendar_events`` contains every symbol-related
    # calendar item supplied by the feed, including events well outside the
    # configured execution-risk window.  Only ``assess_context`` is allowed to
    # turn an event into a hard block because it evaluates the event timestamp
    # against the current scan time.
    if context.has_high_impact_event:
        return finish(_no_trade(symbol, created_at, breakdown, regime, negative, "Yüksek etkili veri riski tanımlanan zaman aralığında.", profile))
    if volatility and volatility.data_anomaly:
        gate_audit["volatility"] = "BLOCK"
        return finish(_no_trade(symbol, created_at, breakdown, regime, negative, "Volatilite kontrolü olası bir veri veya rollover anomalisi tespit etti.", profile))
    gate_audit["volatility"] = "PASS"
    if execution.market_open is False:
        decision_diagnostics["execution_tier"] = "EXECUTION_BLOCK"
        gate_audit["execution"] = "BLOCK"
        return finish(_no_trade(
            symbol, created_at, breakdown, regime, negative,
            "Piyasa kapalı; yeni işlem adayı oluşturulmadı.", profile,
        ))
    if execution.spread_state == SpreadState.UNACCEPTABLE or not execution.data_is_fresh or execution.score < 35:
        decision_diagnostics["execution_tier"] = "EXECUTION_BLOCK"
        gate_audit["execution"] = "BLOCK"
        return finish(_no_trade(symbol, created_at, breakdown, regime, negative, "Güvenilir bir manuel giriş için uygulama kalitesi yetersiz.", profile))
    gate_audit["execution"] = "PASS"
    if execution.score < 55 or execution.spread_state == SpreadState.UNKNOWN:
        decision_diagnostics["execution_tier"] = "EXECUTION_WEAK"
        soft_penalties.append("EXECUTION_WEAK")
    else:
        decision_diagnostics["execution_tier"] = "EXECUTION_OK"
    if technical and technical.quality_score < 40:
        return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, "Teknik kanıt kalitesi yetersiz.", profile, WaitSeverity.NOT_READY))
    if adx.serious_contradiction and breakdown.technical < 55:
        gate_audit["trend"] = "BLOCK"
        return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, adx.rationale, profile, WaitSeverity.HARD_BLOCK))
    if trend.state == AlignmentState.INSUFFICIENT_DATA:
        gate_audit["trend"] = "BLOCK"
        return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, "Çoklu zaman dilimi trend uyumunun oluşması beklenmeli.", profile, WaitSeverity.NOT_READY))
    trend_path = assess_trend_path(trend, direction)
    decision_diagnostics["trend_path"] = trend_path.path.value
    decision_diagnostics["trend_path_reason"] = trend_path.reason
    decision_diagnostics["trend_alignment_score"] = trend_path.alignment_score
    decision_diagnostics["trend_dominant_weight"] = trend_path.dominant_weight
    decision_diagnostics["trend_opposing_weight"] = trend_path.opposing_weight
    for timeframe, code in (
        (Timeframe.M5, "M5_NEUTRAL"),
        (Timeframe.M15, "M15_NEUTRAL"),
    ):
        assessment = trend.assessments.get(timeframe)
        if assessment is not None and assessment.direction == TrendDirection.NEUTRAL:
            soft_penalties.append(code)
    if trend.state == AlignmentState.MIXED and trend_path.path == TrendPath.BLOCK:
        gate_audit["trend"] = "BLOCK"
        return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, "Çoklu zaman dilimi trend uyumunun oluşması beklenmeli.", profile, WaitSeverity.SOFT_CONFLICT))
    gate_audit["trend"] = "PASS"
    if regime.regime == MarketRegime.MANIPULATION:
        return finish(_no_trade(symbol, created_at, breakdown, regime, negative, "Manipülasyon rejiminde yeni giriş için risk kabul edilemez.", profile))
    if regime.regime == MarketRegime.UNKNOWN:
        return finish(_wait(
            symbol, created_at, breakdown, regime, positive, negative,
            "Piyasa rejimi güvenilir biçimde sınıflandırılamadığı için yeni giriş beklemeli.",
            profile, WaitSeverity.NOT_READY,
        ))
    if direction is None:
        severity = WaitSeverity.HARD_BLOCK if _strong_structure_contradiction(trend, structure) else WaitSeverity.NOT_READY
        gate_audit["structure"] = "BLOCK"
        return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, "Trend ve piyasa yapısı yönsel bir avantaj sunmuyor.", profile, severity))
    gate_audit["structure"] = "PASS"
    evidence_direction = EvidenceDirection.BULLISH if direction == TrendDirection.BULLISH else EvidenceDirection.BEARISH
    if technical and technical.dominant_direction not in {EvidenceDirection.NEUTRAL, evidence_direction} and technical.quality_score >= 55:
        return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, "Teknik göstergeler trend ve piyasa yapısıyla belirgin biçimde çelişiyor.", profile, WaitSeverity.HARD_BLOCK))
    if price_action:
        supporting = price_action.bullish_score if direction == TrendDirection.BULLISH else price_action.bearish_score
        opposing = price_action.bearish_score if direction == TrendDirection.BULLISH else price_action.bullish_score
        contradiction = _price_action_contradiction(direction, price_action)
        rejection_path, rejection_reason = _price_action_rejection_ai_path(
            direction=direction, price_action=price_action,
            trend_path=trend_path, confirmation=confirmation,
            regime=regime, technical=technical, adx=adx,
            candidate_confidence=candidate_confidence, profile=profile,
        )
        decision_diagnostics["price_action_supporting"] = supporting
        decision_diagnostics["price_action_opposing"] = opposing
        decision_diagnostics["price_action_contradiction"] = contradiction
        decision_diagnostics["price_action_rejection_ai_path"] = rejection_path
        decision_diagnostics["price_action_rejection_ai_reason"] = rejection_reason
        LOG.info(
            "CONTROLLED_PRICE_ACTION_AI_PATH | symbol=%s | direction=%s | "
            "eligible=%s | reason=%s | supporting=%s | opposing=%s | "
            "confidence=%s | adx=%s | signal_kinds=%s",
            symbol, direction.value, rejection_path, rejection_reason,
            supporting, opposing, candidate_confidence,
            technical.adx if technical is not None else "unavailable",
            tuple(signal.kind for signal in price_action.signals),
        )
        if contradiction and not rejection_path:
            gate_audit["price_action"] = "BLOCK"
            return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, "Fiyat hareketi kanıtları önerilen yönle çelişiyor.", profile, WaitSeverity.HARD_BLOCK))
        if contradiction:
            soft_penalties.append(
                "PRICE_ACTION_FALSE_BREAKOUT_AI_REVIEW"
                if "FALSE_BREAKOUT" in rejection_reason
                else "PRICE_ACTION_REJECTION_AI_REVIEW"
            )
        if supporting < 25:
            soft_penalties.append("SECONDARY_CONFIRMATION_WEAK")
    gate_audit["price_action"] = "PASS"
    news_direction, news_strength = _news_macro_direction(news_macro)
    news_expected = Direction.BULLISH if direction == TrendDirection.BULLISH else Direction.BEARISH
    if news_direction not in {Direction.NEUTRAL, Direction.UNKNOWN, news_expected} and news_strength >= 35:
        return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, "Haber ve makro kanıtlar teknik yönle belirgin biçimde çelişiyor.", profile, WaitSeverity.SOFT_CONFLICT))
    # Human-readable narrative is evidence for the final review, not a
    # machine-control channel.  Previously any sentence containing the word
    # "beklemek" returned WAIT here, even when structured news direction was
    # neutral/supportive and every technical gate was strong.
    if news_macro and "beklemek" in news_macro.narrative.lower():
        decision_diagnostics["news_macro_timing_caution"] = True
        soft_penalties.append("NEWS_MACRO_TIMING_CAUTION_AI_REVIEW")
    correlation_audit = _correlation_gate_assessment(correlation, evidence_direction)
    decision_diagnostics.update({
        "correlation_direction": correlation_audit["direction"],
        "correlation_score": correlation_audit["score"],
        "correlation_independent_sources": correlation_audit["independent_sources"],
        "correlation_gate_result": correlation_audit["result"],
        "correlation_gate_reason": correlation_audit["reason"],
    })
    LOG.info(
        "CORRELATION_GATE_AUDIT | symbol=%s | candidate_direction=%s | "
        "correlation_direction=%s | score=%s | independent_sources=%s | "
        "source_details=%s | result=%s | reason=%s",
        symbol, evidence_direction.value, correlation_audit["direction"],
        correlation_audit["score"], correlation_audit["independent_sources"],
        correlation_audit["source_details"], correlation_audit["result"],
        correlation_audit["reason"],
    )
    if correlation_audit["result"] == "HARD_BLOCK":
        gate_audit["correlation"] = "BLOCK"
        return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, "Varlık kataloğundaki korelasyon kanıtları kurulumla belirgin biçimde çelişiyor.", profile, WaitSeverity.SOFT_CONFLICT))
    gate_audit["correlation"] = "PASS"
    if correlation_audit["result"] == "SOFT_CONFLICT":
        soft_penalties.append("CORRELATION_SOFT_CONFLICT")
    if _is_chase(direction, technical, price_action, structure.zones, price):
        return finish(_wait(symbol, created_at, breakdown, regime, positive, negative, "Kurulum yönsel olarak güçlü ancak karşıt bölge yakınında fazla uzamış; fiyat kovalanmamalı.", profile, WaitSeverity.HARD_BLOCK))
    allow_m5_bypass, m5_bypass_reason = _m5_bypass_eligibility(
        trend_path=trend_path, confirmation=confirmation, regime=regime,
        technical=technical, price_action=price_action, direction=direction,
        adx=adx,
    )
    decision_diagnostics["target_m5_bypass_eligible"] = allow_m5_bypass
    decision_diagnostics["target_m5_bypass_reason"] = m5_bypass_reason
    LOG.info(
        "TARGET_M5_BYPASS_ELIGIBILITY | symbol=%s | direction=%s | "
        "eligible=%s | reason=%s",
        symbol, direction.value, str(allow_m5_bypass).lower(), m5_bypass_reason,
    )
    idea, validation = build_trade_plan(
        direction=direction,
        reference_price=price,
        reference_price_source=reference_price_source,
        entry_zones=tuple(entry_zones) if entry_zones is not None else tuple(structure.zones),
        target_zones=tuple(planning_zones) if planning_zones is not None else tuple(structure.zones),
        setup_atr=setup_atr if setup_atr is not None else technical.atr if technical else 0,
        minimum_rr=profile.minimum_rr if profile else 1.5,
        audit_symbol=symbol,
        allow_isolated_m5_bypass=allow_m5_bypass,
        confirmed_target_breakouts=confirmed_target_breakouts,
        scalp_target_mode=_is_m5_reference_source(reference_price_source),
        allow_scalp_continuation_target=allow_m5_bypass,
    )
    if idea is None:
        reason = validation.problems[0] if validation.problems else "Savunulabilir bir işlem planı bulunmuyor."
        _mark_trade_plan_failure(gate_audit, validation)
        return finish(_wait(
            symbol, created_at, breakdown, regime, positive, negative, reason,
            profile, WaitSeverity.HARD_BLOCK, trade_plan_validation=validation,
        ))
    target_micro_bypass_used = any(
        "Zayıf M5 mikro-bölgesi/kümesi" in str(note)
        or "SCALP_MICRO_TARGET_BYPASS" in str(note)
        or "SCALP_STRONG_SETUP_HTF_BRIDGE" in str(note)
        for note in validation.notes
    )
    scalp_htf_context_used = any(
        "SCALP_HTF_SUPPORT_CONTEXT" in str(note)
        for note in validation.notes
    )
    decision_diagnostics["target_micro_zone_bypass_used"] = target_micro_bypass_used
    decision_diagnostics["target_micro_zone_selected_source"] = (
        idea.target_details[0].source_zone if idea.target_details else "unavailable"
    )
    if target_micro_bypass_used:
        soft_penalties.append("TARGET_MICRO_ZONE_BYPASS_AI_REVIEW")
    if scalp_htf_context_used:
        decision_diagnostics["scalp_htf_support_context"] = True
        soft_penalties.append("SCALP_HTF_CONTEXT_AI_REVIEW")
    gate_audit["stop"] = "PASS"
    gate_audit["targets"] = "PASS"
    gate_audit["min_rr"] = "PASS"
    distance = assess_execution_distance(
        symbol, profile, idea, validation, spread=execution.spread,
    ) if profile is not None else None
    if distance is not None and not distance.passed:
        gate_audit["execution_distance"] = "BLOCK"
        blocked_validation = replace(
            validation,
            is_valid=False,
            problems=(f"{EXECUTION_DISTANCE_CODE}: {distance.reason}",),
            notes=tuple(validation.notes) + (
                f"stop_distance_{distance.distance_unit}={distance.stop_distance_units:.2f}",
                f"stop_distance_atr={distance.stop_distance_atr:.2f}",
                f"tp1_distance_{distance.distance_unit}={distance.tp1_distance_units:.2f}",
                f"tp1_distance_atr={distance.tp1_distance_atr:.2f}",
            ),
        )
        return finish(_wait(
            symbol, created_at, breakdown, regime, positive, negative,
            distance.reason, profile, WaitSeverity.HARD_BLOCK,
            trade_plan_validation=blocked_validation,
        ))
    gate_audit["execution_distance"] = "PASS"
    # Keep the public classifier as the decision seam.  The explicit
    # assessment above is diagnostic metadata only; calling the established
    # classifier preserves integrations/tests that safely override it.
    quality = (
        SetupQuality.B
        if confirmation.tier == ConfirmationTier.CONFIRMATION_DATA_UNAVAILABLE
        else classify_setup_quality(
            direction=direction, trend=trend, structure=structure, regime=regime,
            execution=execution, technical=technical, price_action=price_action,
            correlation=correlation, adx=adx,
        )
    )
    if quality == SetupQuality.B:
        gate_audit["quality"] = "BLOCK"
        quality_reason = (
            "Confirmation değerlendirmesi için gerekli yönsel veri mevcut değil."
            if confirmation.tier == ConfirmationTier.CONFIRMATION_DATA_UNAVAILABLE
            else "Kurulum oluşuyor ancak A/A+ işlem kalitesi için ek teyit gerekiyor."
        )
        return finish(_wait(
            symbol, created_at, breakdown, regime, positive, negative,
            quality_reason,
            profile, WaitSeverity.NOT_READY, quality,
        ))
    gate_audit["quality"] = "PASS"
    decision = Decision.BUY if direction == TrendDirection.BULLISH else Decision.SELL
    confidence = candidate_confidence
    if news_direction == news_expected and news_strength:
        positive.append(AnalysisReason("news_macro", news_macro.narrative, min(100, news_strength), "NewsMacroIntelligence"))
    return finish(MarketAnalysis(
        symbol, created_at, decision, confidence, regime.regime, breakdown,
        f"{decision.value}: kapanmış mum trendi, teknik yapı, piyasa yapısı, volatilite, bağlam ve uygulama kontrolleri geçildi.",
        tuple(positive), tuple(negative),
        invalidation_conditions=("Fiyat, piyasa yapısı ve ATR ile belirlenen geçersizlik seviyesinin ötesinde kapanır.",),
        zones=tuple(structure.zones), trade_idea=idea, data_quality_notes=tuple(execution.notes),
        setup_quality=quality, trade_plan_validation=validation,
    ))


def _m5_bypass_eligibility(
    *, trend_path, confirmation, regime, technical, price_action, direction, adx,
) -> tuple[bool, str]:
    """Require independent momentum evidence before ignoring one M5 pivot."""

    intraday_hierarchy = (
        trend_path.path == TrendPath.PULLBACK_CONTINUATION
        and trend_path.reason == "INTRADAY_H1_M15_HIERARCHY"
    )
    if trend_path.path != TrendPath.STRICT and not intraday_hierarchy:
        return False, "TREND_PATH_NOT_STRICT"
    minimum_dominant_weight = max(
        0, min(100, int(os.getenv("TARGET_M5_BYPASS_MIN_DOMINANT_WEIGHT", "60"))),
    )
    maximum_opposing_weight = max(
        0, min(100, int(os.getenv("TARGET_M5_BYPASS_MAX_OPPOSING_WEIGHT", "5"))),
    )
    if intraday_hierarchy:
        minimum_dominant_weight = max(
            30, min(100, int(os.getenv("TARGET_INTRADAY_BYPASS_MIN_DOMINANT_WEIGHT", "50"))),
        )
        maximum_opposing_weight = max(
            0, min(50, int(os.getenv("TARGET_INTRADAY_BYPASS_MAX_OPPOSING_WEIGHT", "50"))),
        )
    if (
        trend_path.dominant_weight < minimum_dominant_weight
        or trend_path.opposing_weight > maximum_opposing_weight
    ):
        return False, "INSUFFICIENT_MTF_DOMINANCE"
    if confirmation.tier != ConfirmationTier.STRONG_CONFIRMATION:
        return False, "STRONG_CONFIRMATION_REQUIRED"
    if regime.regime not in {
        MarketRegime.STRONG_TREND, MarketRegime.BREAKOUT, MarketRegime.EXPANSION,
    }:
        return False, "REGIME_NOT_MOMENTUM_COMPATIBLE"
    if technical is None or technical.adx < 20 or adx.serious_contradiction:
        return False, "ADX_CONFIRMATION_REQUIRED"
    if technical.adx_state in {AdxState.STRONG_FALLING, AdxState.WEAK_FALLING}:
        return False, "ADX_MOMENTUM_FADING"
    if price_action is None:
        return False, "PRICE_ACTION_REQUIRED"
    supporting = (
        price_action.bullish_score
        if direction == TrendDirection.BULLISH else price_action.bearish_score
    )
    opposing = (
        price_action.bearish_score
        if direction == TrendDirection.BULLISH else price_action.bullish_score
    )
    if supporting < 25 or opposing > supporting:
        return False, "PRICE_ACTION_SUPPORT_REQUIRED"
    return True, (
        "INTRADAY_HIERARCHY_STRONG_CONFIRMATION_AND_MOMENTUM"
        if intraday_hierarchy
        else "STRICT_MTF_STRONG_CONFIRMATION_AND_MOMENTUM"
    )


@dataclass(frozen=True)
class RegimeAdxAssessment:
    adjustment: int
    confirmation: bool
    serious_contradiction: bool
    rationale: str


def assess_regime_adx(technical, regime, price_action=None, *, setup_direction=None) -> RegimeAdxAssessment:
    if technical is None:
        return RegimeAdxAssessment(0, False, False, "ADX kanıtı mevcut değil.")
    value, slope, state = technical.adx, technical.adx_slope, technical.adx_state
    label = regime.regime
    regime_name = _regime_name(label)
    if label in {MarketRegime.STRONG_TREND, MarketRegime.WEAK_TREND}:
        if value >= 30:
            adjustment = 12 if slope >= 0 else 8
            return RegimeAdxAssessment(adjustment, True, False, f"{regime_name}: ADX {value:.1f} ({_adx_state_name(state)}) güçlü yönsel kuvveti doğruluyor.")
        if value >= 25:
            return RegimeAdxAssessment(7 if slope >= 0 else 3, True, False, f"{regime_name}: ADX {value:.1f} iyi bir trend teyidi sağlıyor.")
        if value >= 20:
            return RegimeAdxAssessment(-4 if slope <= 0 else 1, slope > 0, False, f"{regime_name}: ADX {value:.1f} yalnızca zayıf/orta düzey trend teyidi sağlıyor.")
        penalty = -28 if value < 15 else -20
        return RegimeAdxAssessment(penalty, False, True, f"Trend yönü mevcut olsa da ADX {value:.1f} ({_adx_state_name(state)}) seviyesinde ve kaliteli bir trend işlemi için yeterli yönsel kuvvet bulunmuyor.")
    if label == MarketRegime.RANGE:
        return RegimeAdxAssessment(0, False, False, f"Yatay piyasa rejiminde ADX {value:.1f} normaldir ve tek başına negatif kanıt sayılmaz.")
    if label == MarketRegime.BREAKOUT:
        if slope > 0.5:
            adjustment = 14 if value >= 25 else 9
            return RegimeAdxAssessment(adjustment, True, False, f"Kırılım rejiminde ADX {technical.adx_previous:.1f} seviyesinden {value:.1f} seviyesine yükseldi; artan kırılım kuvvetini doğruluyor.")
        if slope < -0.5:
            return RegimeAdxAssessment(-13, False, False, f"Kırılım rejiminde ADX {technical.adx_previous:.1f} seviyesinden {value:.1f} seviyesine düştü; momentum teyidi zayıflıyor.")
        return RegimeAdxAssessment(-3, False, False, f"Kırılım rejiminde ADX {value:.1f} yatay; devam hareketi için sınırlı teyit sağlıyor.")
    if label == MarketRegime.COMPRESSION:
        return RegimeAdxAssessment(0, False, False, f"Sıkışma rejiminde düşük ADX {value:.1f} beklenen bir durumdur; otomatik ret nedeni değildir ancak kırılımı doğrulamaz.")
    if label == MarketRegime.EXPANSION:
        expected = (
            EvidenceDirection.BULLISH if setup_direction == TrendDirection.BULLISH
            else EvidenceDirection.BEARISH if setup_direction == TrendDirection.BEARISH
            else None
        )
        displacements = tuple(item for item in price_action.signals if item.kind == "displacement") if price_action else ()
        matching_displacement = bool(expected and any(item.direction == expected for item in displacements))
        opposite_displacement = bool(expected and any(item.direction not in {expected, EvidenceDirection.NEUTRAL} for item in displacements))
        if slope > 0.5 and matching_displacement:
            return RegimeAdxAssessment(14, True, False, f"Genişleme rejiminde yükselen ADX {value:.1f} ve displacement birlikte yönsel genişlemeyi doğruluyor.")
        if slope > 0.5 and opposite_displacement:
            return RegimeAdxAssessment(-8, False, False, f"Genişleme rejiminde ADX {value:.1f} yükseliyor ancak displacement kurulum yönünün tersinde; ortak yön teyidi oluşmadı.")
        if slope > 0.5:
            return RegimeAdxAssessment(7, True, False, f"Genişleme rejiminde yükselen ADX {value:.1f} hareketi destekliyor ancak displacement teyidi bulunmuyor.")
        if slope < -0.5:
            return RegimeAdxAssessment(-10, False, False, f"Genişleme rejiminde düşen ADX {value:.1f}, hareketin yoruluyor olabileceğini gösteriyor.")
    return RegimeAdxAssessment(0, False, False, f"{regime_name}: ADX {value:.1f} nötr destekleyici bağlam olarak korunuyor.")


def _regime_name(regime: MarketRegime) -> str:
    return {
        MarketRegime.STRONG_TREND: "Güçlü trend", MarketRegime.WEAK_TREND: "Zayıf trend",
        MarketRegime.RANGE: "Yatay piyasa", MarketRegime.COMPRESSION: "Sıkışma",
        MarketRegime.EXPANSION: "Genişleme", MarketRegime.BREAKOUT: "Kırılım",
        MarketRegime.NEWS_DRIVEN: "Haber odaklı piyasa", MarketRegime.MANIPULATION: "Manipülasyon",
        MarketRegime.MEAN_REVERSION: "Ortalamaya dönüş", MarketRegime.UNKNOWN: "Belirsiz rejim",
        MarketRegime.ACCUMULATION: "Birikim", MarketRegime.DISTRIBUTION: "Dağıtım",
    }[regime]


def _adx_state_name(state: AdxState) -> str:
    return {
        AdxState.STRONG_RISING: "güçlü ve yükseliyor", AdxState.STRONG_FALLING: "güçlü ancak düşüyor",
        AdxState.STRONG_FLAT: "güçlü ve yatay", AdxState.WEAK_RISING: "zayıf ancak yükseliyor",
        AdxState.WEAK_FLAT: "zayıf ve yatay", AdxState.WEAK_FALLING: "zayıf ve düşüyor",
    }[state]


def _confidence(trend, structure, context, execution, technical=None, price_action=None, volatility=None, correlation=None, session=None, adx=None, setup_direction=None):
    technical_score = _finite_score(technical.quality_score if technical else (80 if structure.bias != StructureBias.NEUTRAL else 45))
    if adx:
        technical_score = min(100, max(0, technical_score + adx.adjustment))
    liquidity = 85 if structure.liquidity_sweep != LiquiditySweep.NONE else 55
    trend_score = _finite_score(trend.alignment_score) if trend.state not in {AlignmentState.MIXED, AlignmentState.INSUFFICIENT_DATA} else 35
    structure_score = _finite_score(price_action.confirmation_score) if price_action else (75 if structure.bias not in {StructureBias.NEUTRAL, StructureBias.INSUFFICIENT_DATA} else 40)
    return ConfidenceBreakdown(
        technical_score, _finite_score(context.macro_score), _finite_score(context.news_score), liquidity, trend_score, _finite_score(execution.score),
        structure_score, _finite_score(volatility.quality_score) if volatility else 50,
        _candidate_relative_correlation_score(correlation, setup_direction),
        _finite_score(session.liquidity_quality) if session else 50,
    )


def _candidate_relative_correlation_score(correlation, setup_direction) -> int:
    """Express correlation confidence relative to the actual setup direction."""
    if correlation is None or setup_direction not in {TrendDirection.BULLISH, TrendDirection.BEARISH}:
        return 50
    expected = EvidenceDirection.BULLISH if setup_direction == TrendDirection.BULLISH else EvidenceDirection.BEARISH
    if correlation.direction == EvidenceDirection.NEUTRAL:
        return 50
    score = _finite_score(correlation.score, 50)
    return score if correlation.direction == expected else max(0, 100 - score)


def _correlation_gate_assessment(correlation, expected: EvidenceDirection) -> dict[str, object]:
    if correlation is None:
        return {
            "direction": EvidenceDirection.NEUTRAL.value, "score": 50,
            "independent_sources": 0, "source_details": "none",
            "result": "PASS", "reason": "NO_CORRELATION_EVIDENCE",
        }
    opposite = correlation.direction not in {EvidenceDirection.NEUTRAL, expected}
    if correlation.direction == EvidenceDirection.BULLISH:
        sources = tuple(getattr(correlation, "bullish_sources", ()) or ())
        fallback_details = tuple(correlation.confirmations)
    elif correlation.direction == EvidenceDirection.BEARISH:
        sources = tuple(getattr(correlation, "bearish_sources", ()) or ())
        fallback_details = tuple(correlation.contradictions)
    else:
        sources, fallback_details = (), ()
    independent_sources = len(set(sources))
    if opposite and independent_sources == 0 and fallback_details:
        independent_sources = 1
    details = tuple(getattr(correlation, "source_details", ()) or ()) or fallback_details
    if not opposite:
        result, reason = "PASS", "ALIGNED_OR_NEUTRAL"
    elif correlation.score >= 80 and independent_sources >= 2:
        result, reason = "HARD_BLOCK", "OPPOSITE_SCORE_80_PLUS_WITH_TWO_SOURCES"
    else:
        result, reason = "SOFT_CONFLICT", "OPPOSITE_EVIDENCE_BELOW_HARD_BLOCK_REQUIREMENTS"
    return {
        "direction": correlation.direction.value, "score": correlation.score,
        "independent_sources": independent_sources,
        "source_details": ";".join(str(item).replace("|", "/") for item in details) or "none",
        "result": result, "reason": reason,
    }


def _finite_score(value, fallback: int = 0) -> int:
    try:
        numeric = float(value)
    except (OverflowError, TypeError, ValueError):
        return fallback
    if not isfinite(numeric):
        return fallback
    return max(0, min(100, round(numeric)))


def _reasons(trend, structure, regime, context, execution, technical=None, price_action=None, volatility=None, correlation=None, session=None, adx=None, setup_direction=None):
    positive = [AnalysisReason("trend", item, 20, "multi_timeframe") for item in trend.rationale]
    positive += [AnalysisReason("structure", item, 15, "market_structure") for item in structure.rationale]
    negative = [AnalysisReason("regime", item, -15, "market_regime") for item in regime.rationale if regime.regime.value in {"news_driven", "compression", "manipulation", "unknown"}]
    negative += [AnalysisReason("context", item, -25, "context") for item in context.rationale if context.has_high_impact_event]
    if technical:
        positive += [AnalysisReason("technical", item, 12, "technical_evidence") for item in technical.rationale[:5]]
    if adx:
        target = positive if adx.adjustment > 0 else negative if adx.adjustment < 0 else positive
        target.append(AnalysisReason("adx_regime", adx.rationale, max(-100, min(100, adx.adjustment * 3)), "technical_evidence+market_regime"))
    if price_action:
        positive += [AnalysisReason("price_action", item, 15, "price_action") for item in price_action.rationale[:4]]
    if volatility:
        target = negative if volatility.data_anomaly or volatility.news_spike else positive
        target += [AnalysisReason("volatility", item, -30 if target is negative else 8, "volatility") for item in volatility.rationale]
    if correlation:
        if setup_direction == TrendDirection.BEARISH:
            # Catalogue confirmations describe bullish asset pressure and are
            # therefore contradictory to a SELL setup; bearish observations
            # support it. Never reward an opposite absolute score.
            negative += [AnalysisReason("correlation", item, -15, "asset_catalogue") for item in correlation.confirmations]
            positive += [AnalysisReason("correlation", item, 10, "asset_catalogue") for item in correlation.contradictions]
        else:
            positive += [AnalysisReason("correlation", item, 10, "asset_catalogue") for item in correlation.confirmations]
            negative += [AnalysisReason("correlation", item, -15, "asset_catalogue") for item in correlation.contradictions]
    if session:
        target = positive if session.relevant else negative
        target += [AnalysisReason("session", item, 8 if session.relevant else -10, "session_intelligence") for item in session.rationale]
    negative += [AnalysisReason("execution", item, -20, "execution") for item in execution.notes]
    if execution.spread_state == SpreadState.UNKNOWN:
        negative.append(AnalysisReason("execution", "Broker üzerindeki güncel spread bilinmiyor ve işleme girmeden önce manuel olarak kontrol edilmeli.", -12, "execution"))
    return positive, negative


def _direction(trend, structure, *, profile: AssetProfile | None = None):
    intraday = _intraday_setup_direction(trend)
    candidate = intraday or trend.direction
    if candidate == TrendDirection.BULLISH and structure.bias == StructureBias.BULLISH:
        return TrendDirection.BULLISH
    if candidate == TrendDirection.BEARISH and structure.bias == StructureBias.BEARISH:
        return TrendDirection.BEARISH

    # M5/M15 are the execution-direction engines for the scalp families.  IG
    # outages can leave H1 unavailable/stale while Yahoo still has two fresh,
    # completed lower-timeframe candles.  Previously that produced NO_DIRECTION
    # even when M5 + M15 + structure agreed.  Keep this escape hatch scoped to
    # indices/metals/energy; the working FX direction path is unchanged.
    if (
        profile is not None
        and profile.asset_class in {AssetClass.INDEX, AssetClass.METAL, AssetClass.ENERGY}
        and os.getenv("SCALP_FAMILY_M5_M15_DIRECTION_ENABLED", "true").lower() == "true"
    ):
        assessments = trend.assessments
        m5 = assessments.get(Timeframe.M5)
        m15 = assessments.get(Timeframe.M15)
        if (
            m5 is not None and m15 is not None
            and m5.direction == m15.direction
            and m5.direction in {TrendDirection.BULLISH, TrendDirection.BEARISH}
        ):
            if m5.direction == TrendDirection.BULLISH and structure.bias == StructureBias.BULLISH:
                return TrendDirection.BULLISH
            if m5.direction == TrendDirection.BEARISH and structure.bias == StructureBias.BEARISH:
                return TrendDirection.BEARISH
    return None


def _intraday_setup_direction(trend) -> TrendDirection | None:
    assessments = trend.assessments
    primary = assessments.get(Timeframe.H1)
    if primary is None or primary.direction not in {TrendDirection.BULLISH, TrendDirection.BEARISH}:
        return None
    secondary = [assessments.get(item) for item in (Timeframe.M15, Timeframe.M5)]
    matching = sum(item is not None and item.direction == primary.direction for item in secondary)
    opposing = sum(
        item is not None and item.direction in {TrendDirection.BULLISH, TrendDirection.BEARISH}
        and item.direction != primary.direction for item in secondary
    )
    return primary.direction if matching >= 1 and opposing <= 1 else None


def _intraday_aligned(trend, direction) -> bool:
    return direction is not None and _intraday_setup_direction(trend) == direction


def assess_trend_path(
    trend: MultiTimeframeTrend, direction: TrendDirection | None,
) -> TrendPathAssessment:
    directions = {
        timeframe: assessment.direction
        for timeframe, assessment in trend.assessments.items()
    }
    return assess_trend_path_directions(directions, direction)


def assess_trend_path_directions(
    directions: Mapping[Timeframe, TrendDirection],
    direction: TrendDirection | None,
) -> TrendPathAssessment:
    """Preserve the strict gate and add one conservative mixed-trend path."""
    if direction not in {TrendDirection.BULLISH, TrendDirection.BEARISH}:
        return TrendPathAssessment(TrendPath.BLOCK, 0, 0, 0, "DIRECTION_UNAVAILABLE")
    normalized = {
        timeframe: directions.get(timeframe, TrendDirection.INSUFFICIENT_DATA)
        for timeframe in _TIMEFRAME_WEIGHTS
    }
    opposite = (
        TrendDirection.BEARISH
        if direction == TrendDirection.BULLISH else TrendDirection.BULLISH
    )
    dominant_weight = sum(
        _TIMEFRAME_WEIGHTS[timeframe]
        for timeframe, value in normalized.items() if value == direction
    )
    opposing_weight = sum(
        _TIMEFRAME_WEIGHTS[timeframe]
        for timeframe, value in normalized.items() if value == opposite
    )
    directional_weight = dominant_weight + opposing_weight
    alignment_score = (
        round(dominant_weight / directional_weight * 100)
        if directional_weight else 0
    )

    primary = normalized[Timeframe.H1]
    intraday = (normalized[Timeframe.M15], normalized[Timeframe.M5])
    matching = sum(value == primary for value in intraday)
    intraday_opposing = sum(
        value in {TrendDirection.BULLISH, TrendDirection.BEARISH}
        and value != primary for value in intraday
    )
    strict_intraday = (
        primary == direction and matching >= 1 and intraday_opposing <= 1
    )
    # An H1 + lower-timeframe match is not STRICT when H4/D1/W1 carries the
    # greater combined weight.  One weekly background disagreement may remain
    # a soft conflict, but the old ``or strict_intraday`` shortcut could label
    # dominant=30/opposing=50 evidence as STRICT, contradicting its own audit.
    if opposing_weight == 0 or (
        strict_intraday
        and dominant_weight > opposing_weight
    ):
        return TrendPathAssessment(
            TrendPath.STRICT, alignment_score, dominant_weight,
            opposing_weight, "EXISTING_STRICT_ALIGNMENT",
        )

    minimum_alignment = _env_int("HTF_CONTINUATION_ALIGNMENT_MIN", 90, 0, 100)
    maximum_opposing = _env_int(
        "HTF_CONTINUATION_MAX_OPPOSING_WEIGHT", 10, 0, 100,
    )
    # Intraday hierarchy: when H1 and M15 agree, H4 is aligned/neutral and M5
    # is not actively opposite, D1/W1 disagreement is context rather than an
    # automatic veto.  Downstream confirmation, RR, execution and mandatory AI
    # review still apply.  This path is intentionally bounded and configurable.
    # Scalp hierarchy: M5 + M15 are the primary direction engines.  When both
    # agree and H1 is aligned/neutral, H4/D1/W1 become context rather than a
    # veto.  This specifically prevents swing-timeframe disagreement from
    # starving a five-minute strategy while still rejecting lower-TF conflict.
    if os.getenv("SCALP_M5_M15_TREND_PATH_ENABLED", "true").lower() == "true":
        scalp_max_opposing = _env_int("SCALP_M5_M15_MAX_OPPOSING_WEIGHT", 50, 0, 100)
        if (
            normalized[Timeframe.M5] == direction
            and normalized[Timeframe.M15] == direction
            and normalized[Timeframe.H1] in {direction, TrendDirection.NEUTRAL}
            and dominant_weight >= 15
            and opposing_weight <= scalp_max_opposing
        ):
            return TrendPathAssessment(
                TrendPath.PULLBACK_CONTINUATION, alignment_score, dominant_weight,
                opposing_weight, "SCALP_M5_M15_HIERARCHY",
            )

    if os.getenv("SCALP_H1_M15_PRIMARY_TREND_ENABLED", "true").lower() == "true":
        scalp_h1_m15_max_opposing = _env_int(
            "SCALP_H1_M15_MAX_OPPOSING_WEIGHT", 50, 0, 100,
        )
        scalp_h1_m15_min_dominant = _env_int(
            "SCALP_H1_M15_MIN_DOMINANT_WEIGHT", 25, 0, 100,
        )
        if (
            normalized[Timeframe.H1] == direction
            and normalized[Timeframe.M15] == direction
            and normalized[Timeframe.M5] in {direction, TrendDirection.NEUTRAL}
            and dominant_weight >= scalp_h1_m15_min_dominant
            and opposing_weight <= scalp_h1_m15_max_opposing
        ):
            return TrendPathAssessment(
                TrendPath.PULLBACK_CONTINUATION, alignment_score, dominant_weight,
                opposing_weight, "SCALP_H1_M15_PRIMARY_HIERARCHY",
            )

    # Neutral lower-timeframe bridge for the scalp lane. A neutral M5/M15 is
    # absence of directional evidence, not an opposite signal. We therefore allow
    # one neutral lower timeframe to reach the normal downstream structure/PA/RR/
    # confirmation/AI gates when the other execution timeframe and H1 context agree.
    # An actively opposite M5 or M15 is never bridged here.
    if os.getenv("SCALP_NEUTRAL_TF_BRIDGE_ENABLED", "true").lower() == "true":
        bridge_max_opposing = _env_int(
            "SCALP_NEUTRAL_TF_BRIDGE_MAX_OPPOSING_WEIGHT", 25, 0, 100,
        )
        bridge_min_dominant = _env_int(
            "SCALP_NEUTRAL_TF_BRIDGE_MIN_DOMINANT_WEIGHT", 20, 0, 100,
        )
        m5 = normalized[Timeframe.M5]
        m15 = normalized[Timeframe.M15]
        h1 = normalized[Timeframe.H1]
        h4 = normalized[Timeframe.H4]
        lower_tf_bridge = (
            (m15 == direction and m5 == TrendDirection.NEUTRAL
             and h1 in {direction, TrendDirection.NEUTRAL}
             and h4 in {direction, TrendDirection.NEUTRAL}
             and direction in {h1, h4})
            or
            (m5 == direction and m15 == TrendDirection.NEUTRAL
             and h1 == direction
             and h4 in {direction, TrendDirection.NEUTRAL})
        )
        if (
            lower_tf_bridge
            and dominant_weight >= bridge_min_dominant
            and opposing_weight <= bridge_max_opposing
        ):
            return TrendPathAssessment(
                TrendPath.PULLBACK_CONTINUATION, alignment_score, dominant_weight,
                opposing_weight, "SCALP_NEUTRAL_TF_BRIDGE",
            )

    if os.getenv("INTRADAY_TREND_HIERARCHY_ENABLED", "true").lower() == "true":
        intraday_max_opposing = _env_int(
            "INTRADAY_TREND_MAX_OPPOSING_WEIGHT", 50, 0, 100,
        )
        intraday_min_dominant = _env_int(
            "INTRADAY_TREND_MIN_DOMINANT_WEIGHT", 30, 0, 100,
        )
        if (
            normalized[Timeframe.H1] == direction
            and normalized[Timeframe.M15] == direction
            and normalized[Timeframe.H4] in {direction, TrendDirection.NEUTRAL}
            and normalized[Timeframe.M5] in {direction, TrendDirection.NEUTRAL}
            and dominant_weight >= intraday_min_dominant
            and opposing_weight <= intraday_max_opposing
            and dominant_weight >= 30
        ):
            return TrendPathAssessment(
                TrendPath.PULLBACK_CONTINUATION, alignment_score, dominant_weight,
                opposing_weight, "INTRADAY_H1_M15_HIERARCHY",
            )

    if alignment_score < minimum_alignment:
        return TrendPathAssessment(
            TrendPath.BLOCK, alignment_score, dominant_weight, opposing_weight,
            "ALIGNMENT_BELOW_CONTINUATION_MINIMUM",
        )
    if opposing_weight > maximum_opposing:
        return TrendPathAssessment(
            TrendPath.BLOCK, alignment_score, dominant_weight, opposing_weight,
            "OPPOSING_WEIGHT_ABOVE_CONTINUATION_MAXIMUM",
        )
    if normalized[Timeframe.H1] != direction:
        return TrendPathAssessment(
            TrendPath.BLOCK, alignment_score, dominant_weight, opposing_weight,
            "H1_NOT_WITH_CANDIDATE",
        )
    if normalized[Timeframe.H4] != direction:
        return TrendPathAssessment(
            TrendPath.BLOCK, alignment_score, dominant_weight, opposing_weight,
            "H4_NOT_WITH_CANDIDATE",
        )
    allowed_htf = {direction, TrendDirection.NEUTRAL}
    daily = normalized[Timeframe.DAILY]
    weekly = normalized[Timeframe.WEEKLY]
    if daily not in allowed_htf or weekly not in allowed_htf:
        return TrendPathAssessment(
            TrendPath.BLOCK, alignment_score, dominant_weight, opposing_weight,
            "D1_OR_W1_OPPOSES_OR_IS_UNAVAILABLE",
        )
    if direction not in {daily, weekly}:
        return TrendPathAssessment(
            TrendPath.BLOCK, alignment_score, dominant_weight, opposing_weight,
            "D1_AND_W1_LACK_CANDIDATE_CONFIRMATION",
        )
    if normalized[Timeframe.M15] not in {direction, TrendDirection.NEUTRAL}:
        return TrendPathAssessment(
            TrendPath.BLOCK, alignment_score, dominant_weight, opposing_weight,
            "M15_OPPOSES_OR_IS_UNAVAILABLE",
        )
    if normalized[Timeframe.M5] not in {
        direction, opposite, TrendDirection.NEUTRAL,
    }:
        return TrendPathAssessment(
            TrendPath.BLOCK, alignment_score, dominant_weight, opposing_weight,
            "M5_IS_UNAVAILABLE",
        )
    return TrendPathAssessment(
        TrendPath.PULLBACK_CONTINUATION, alignment_score, dominant_weight,
        opposing_weight, "HTF_DOMINANCE_WITH_M5_PULLBACK",
    )


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return value if isfinite(value) else default



def _is_m5_reference_source(value: object) -> bool:
    """Recognize completed five-minute references regardless of provider label style.

    Providers historically emitted both ``M5 kapanmış mum`` and ``5m kapanmış mum``.
    Treating only the former as scalp mode silently restored the higher asset-profile
    RR floor for commodities and some fallback routes.
    """
    text = str(value or "").strip().casefold().replace(" ", "")
    return text.startswith("m5") or text.startswith("5m")


def _strong_structure_contradiction(trend, structure) -> bool:
    return (
        trend.direction == TrendDirection.BULLISH and structure.bias == StructureBias.BEARISH
    ) or (
        trend.direction == TrendDirection.BEARISH and structure.bias == StructureBias.BULLISH
    )


def classify_setup_quality(
    *, direction, trend, structure, regime, execution, technical=None,
    price_action=None, correlation=None, adx=None,
) -> SetupQuality:
    """Classify confluence through explicit strong/normal/insufficient tiers."""
    return _quality_from_confirmation(assess_confirmation(
        direction=direction, trend=trend, structure=structure, regime=regime,
        execution=execution, technical=technical, price_action=price_action,
        correlation=correlation, adx=adx,
    ))


def assess_confirmation(
    *, direction, trend, structure, regime, execution, technical=None,
    price_action=None, correlation=None, adx=None,
) -> ConfirmationAssessment:
    """Separate absent/neutral evidence from actual directional contradiction."""
    data_unavailable = (
        direction not in {TrendDirection.BULLISH, TrendDirection.BEARISH}
        or trend.state == AlignmentState.INSUFFICIENT_DATA
        or structure.bias == StructureBias.INSUFFICIENT_DATA
        or technical is not None and technical.quality_score == 0
    )
    if data_unavailable:
        return ConfirmationAssessment(
            ConfirmationTier.CONFIRMATION_DATA_UNAVAILABLE, 0, 0,
            ("CONFIRMATION_DATA_UNAVAILABLE",), False,
            "REQUIRED_DIRECTIONAL_EVIDENCE_UNAVAILABLE",
        )
    expected = EvidenceDirection.BULLISH if direction == TrendDirection.BULLISH else EvidenceDirection.BEARISH
    confirmations = 1  # Directional structure is required before this function.
    contradictions = 0
    evidence = ["DIRECTIONAL_STRUCTURE"]
    if trend.state in {AlignmentState.ALIGNED_BULLISH, AlignmentState.ALIGNED_BEARISH} or _intraday_aligned(trend, direction):
        confirmations += 1
        evidence.append("TREND")
    if technical:
        if technical.dominant_direction == expected and technical.quality_score >= 55:
            confirmations += 1
            evidence.append("TECHNICAL")
        elif (
            technical.dominant_direction not in {EvidenceDirection.NEUTRAL, expected}
            and technical.quality_score >= 55
        ):
            contradictions += 1
            evidence.append("TECHNICAL_CONTRADICTION")
    if price_action:
        supporting = price_action.bullish_score if direction == TrendDirection.BULLISH else price_action.bearish_score
        opposing = price_action.bearish_score if direction == TrendDirection.BULLISH else price_action.bullish_score
        if supporting >= opposing and supporting >= 25:
            confirmations += 1
            evidence.append("PRICE_ACTION")
        elif _price_action_contradiction(direction, price_action):
            contradictions += 1
            evidence.append("PRICE_ACTION_CONTRADICTION")
    if adx and adx.confirmation:
        confirmations += 1
        evidence.append("ADX")
    if regime.regime in {MarketRegime.STRONG_TREND, MarketRegime.BREAKOUT, MarketRegime.EXPANSION}:
        confirmations += 1
        evidence.append("REGIME")
    if execution.data_is_fresh and execution.score >= 55 and execution.spread_state != SpreadState.UNACCEPTABLE:
        confirmations += 1
        evidence.append("EXECUTION")
    if (
        correlation
        and correlation.direction not in {EvidenceDirection.NEUTRAL, expected}
    ):
        contradictions += 1
        audit = _correlation_gate_assessment(correlation, expected)
        evidence.append(
            "CORRELATION_CONTRADICTION"
            if audit["result"] == "HARD_BLOCK" else "CORRELATION_SOFT_CONFLICT"
        )
    if confirmations >= 6 and contradictions == 0:
        tier = ConfirmationTier.STRONG_CONFIRMATION
    elif confirmations >= 4 and contradictions <= 1:
        tier = ConfirmationTier.NORMAL_CONFIRMATION
    else:
        tier = ConfirmationTier.INSUFFICIENT_CONFIRMATION
    reason = (
        "STRONG_CONFLUENCE" if tier == ConfirmationTier.STRONG_CONFIRMATION
        else "NORMAL_CONFLUENCE" if tier == ConfirmationTier.NORMAL_CONFIRMATION
        else "INSUFFICIENT_INDEPENDENT_CONFIRMATION"
    )
    return ConfirmationAssessment(
        tier, confirmations, contradictions, tuple(evidence), True, reason,
    )


def _quality_from_confirmation(confirmation: ConfirmationAssessment) -> SetupQuality:
    if confirmation.tier == ConfirmationTier.STRONG_CONFIRMATION:
        return SetupQuality.A_PLUS
    if confirmation.tier == ConfirmationTier.NORMAL_CONFIRMATION:
        return SetupQuality.A
    return SetupQuality.B


def _price_action_contradiction(direction, price_action) -> bool:
    """Hard-block only explicit, strong evidence against the candidate."""
    if direction not in {TrendDirection.BULLISH, TrendDirection.BEARISH} or price_action is None:
        return False
    opposite = (
        EvidenceDirection.BEARISH
        if direction == TrendDirection.BULLISH else EvidenceDirection.BULLISH
    )
    hard_kinds = {
        "bos", "choch", "displacement", "false_breakout", "rejection_wick",
    }
    strong_opposite = any(
        signal.direction == opposite
        and signal.strength >= 60
        and signal.kind.casefold() in hard_kinds
        for signal in price_action.signals
    )
    return strong_opposite


def _price_action_rejection_ai_path(
    *, direction, price_action, trend_path, confirmation, regime, technical, adx,
    candidate_confidence=0, profile: AssetProfile | None = None,
) -> tuple[bool, str]:
    """Route one isolated candle contradiction to mandatory AI review.

    BOS, CHOCH and displacement evidence remain deterministic hard blocks.
    This path only handles one moderate rejection wick or failed breakout when
    independent trend, momentum and confirmation requirements are unusually
    strong.  The unchanged SL, TP1 RR, execution-distance and final live-price
    gates still run afterwards.
    """

    if os.getenv(
        "CONTROLLED_PRICE_ACTION_REJECTION_AI_PATH_ENABLED", "true",
    ).strip().casefold() != "true":
        return False, "DISABLED"
    if direction not in {TrendDirection.BULLISH, TrendDirection.BEARISH} or price_action is None:
        return False, "DIRECTION_OR_PRICE_ACTION_UNAVAILABLE"
    opposite = (
        EvidenceDirection.BEARISH
        if direction == TrendDirection.BULLISH else EvidenceDirection.BULLISH
    )
    strong_opposite = tuple(
        signal for signal in price_action.signals
        if signal.direction == opposite and signal.strength >= 60
    )
    if not strong_opposite:
        return False, "NO_STRONG_OPPOSITE_SIGNAL"

    # Strong index/metal/energy continuation setups should not be killed by a
    # single noisy lower-TF price-action cluster.  This does NOT approve the
    # trade: it only routes the contradiction to the mandatory AI last-mile
    # reviewer while all stop/target/RR/live-execution gates remain intact.
    family_ai_bridge = bool(
        profile is not None
        and profile.asset_class in {AssetClass.INDEX, AssetClass.METAL, AssetClass.ENERGY}
        and os.getenv("SCALP_FAMILY_STRONG_TREND_PA_AI_BRIDGE", "true").lower() == "true"
        and trend_path.path == TrendPath.STRICT
        and trend_path.alignment_score >= _env_float("SCALP_FAMILY_PA_MIN_ALIGNMENT", 95.0)
        and trend_path.opposing_weight <= _env_float("SCALP_FAMILY_PA_MAX_OPPOSING_WEIGHT", 0.0)
        and candidate_confidence >= _env_float("SCALP_FAMILY_PA_MIN_CONFIDENCE", 72.0)
        and confirmation.confirmations >= 6
        and confirmation.contradictions <= 1
        and regime.regime in {MarketRegime.STRONG_TREND, MarketRegime.BREAKOUT, MarketRegime.EXPANSION}
        and technical is not None
        and adx is not None
        and not adx.serious_contradiction
        and technical.adx >= _env_float("SCALP_FAMILY_PA_MIN_ADX", 30.0)
    )
    if family_ai_bridge:
        expected = (
            EvidenceDirection.BULLISH
            if direction == TrendDirection.BULLISH else EvidenceDirection.BEARISH
        )
        opposing_score = (
            price_action.bearish_score
            if direction == TrendDirection.BULLISH else price_action.bullish_score
        )
        if (
            technical.dominant_direction == expected
            and opposing_score <= _env_float("SCALP_FAMILY_PA_MAX_OPPOSING_SCORE", 55.0)
        ):
            return True, "SCALP_FAMILY_STRONG_TREND_PRICE_ACTION_AI_REVIEW"

    allowed_kinds = {"rejection_wick", "false_breakout"}
    if any(signal.kind.casefold() not in allowed_kinds for signal in strong_opposite):
        return False, "STRUCTURAL_PRICE_ACTION_CONTRADICTION"
    if len(strong_opposite) != 1:
        return False, "MULTIPLE_PRICE_ACTION_CONTRADICTIONS"
    contradiction_kind = strong_opposite[0].kind.casefold()
    supporting = (
        price_action.bullish_score
        if direction == TrendDirection.BULLISH else price_action.bearish_score
    )
    opposing = (
        price_action.bearish_score
        if direction == TrendDirection.BULLISH else price_action.bullish_score
    )
    minimum_candidate_confidence = _env_float(
        "CONTROLLED_PRICE_ACTION_MIN_CONFIDENCE", 68.0,
    )
    expanded_path = candidate_confidence >= minimum_candidate_confidence
    if contradiction_kind == "false_breakout" and not expanded_path:
        return False, "CANDIDATE_CONFIDENCE_TOO_LOW"
    if trend_path.path != TrendPath.STRICT:
        return False, "TREND_PATH_NOT_STRICT"
    if trend_path.alignment_score < _env_float("CONTROLLED_PRICE_ACTION_MIN_ALIGNMENT", 90.0):
        return False, "TREND_ALIGNMENT_TOO_LOW"
    minimum_dominant_weight = (
        _env_float("CONTROLLED_PRICE_ACTION_MIN_DOMINANT_WEIGHT", 60.0)
        if expanded_path else 85.0
    )
    if (
        trend_path.dominant_weight < minimum_dominant_weight
        or trend_path.opposing_weight
        > _env_float("CONTROLLED_PRICE_ACTION_MAX_OPPOSING_WEIGHT", 5.0)
    ):
        return False, "INSUFFICIENT_MTF_DOMINANCE"
    if regime.regime not in {
        MarketRegime.STRONG_TREND, MarketRegime.BREAKOUT, MarketRegime.EXPANSION,
    }:
        return False, "REGIME_NOT_MOMENTUM_COMPATIBLE"
    expected = (
        EvidenceDirection.BULLISH
        if direction == TrendDirection.BULLISH else EvidenceDirection.BEARISH
    )
    minimum_technical_quality = 55.0 if expanded_path else 65.0
    if (
        technical is None or technical.quality_score < minimum_technical_quality
        or technical.dominant_direction != expected
    ):
        return False, "TECHNICAL_CONFIRMATION_REQUIRED"
    if (
        adx is None or adx.serious_contradiction or not adx.confirmation
        or technical.adx < _env_float("CONTROLLED_PRICE_ACTION_MIN_ADX", 25.0)
    ):
        return False, "ADX_CONFIRMATION_REQUIRED"
    if confirmation.confirmations < 6 or confirmation.contradictions > 1:
        return False, "INDEPENDENT_CONFIRMATION_REQUIRED"
    minimum_supporting = _env_float(
        "CONTROLLED_PRICE_ACTION_MIN_SUPPORTING_SCORE", 18.0,
    )
    maximum_opposing = _env_float(
        "CONTROLLED_PRICE_ACTION_MAX_OPPOSING_SCORE", 45.0,
    )
    maximum_gap = _env_float("CONTROLLED_PRICE_ACTION_MAX_SCORE_GAP", 20.0)
    if supporting < minimum_supporting:
        return False, "PRICE_ACTION_SUPPORT_TOO_LOW"
    if opposing > maximum_opposing or opposing - supporting > maximum_gap:
        return False, "PRICE_ACTION_SCORE_TOO_OPPOSED"
    if contradiction_kind == "false_breakout":
        return True, "ISOLATED_FALSE_BREAKOUT_WITH_STRICT_MTF_AND_ADX"
    return True, "ISOLATED_REJECTION_WICK_WITH_STRICT_MTF_AND_ADX"


def _news_macro_direction(context):
    if context is None:
        return Direction.UNKNOWN, 0
    evidence = (*context.event_impacts, *context.macro_evidence)
    bullish = sum(item.strength for item in evidence if item.direction == Direction.BULLISH)
    bearish = sum(item.strength for item in evidence if item.direction == Direction.BEARISH)
    if bullish == bearish:
        return Direction.NEUTRAL, 0
    return (Direction.BULLISH if bullish > bearish else Direction.BEARISH), min(100, round(abs(bullish - bearish) / max(1, len(evidence))))


def _overall_confidence(breakdown, regime_score, weights: Mapping[str, float] | None = None):
    values, weights = breakdown.as_dict(), weights or {}
    safe = {
        name: float(value) for name, value in values.items()
        if isinstance(value, (int, float)) and isfinite(float(value))
    }
    safe_regime = float(regime_score) if isinstance(regime_score, (int, float)) and isfinite(float(regime_score)) else 0.0
    safe_weights = {
        name: float(weights.get(name, 1.0))
        for name in safe
        if isfinite(float(weights.get(name, 1.0))) and float(weights.get(name, 1.0)) > 0
    }
    numerator = sum(safe[name] * safe_weights.get(name, 1.0) for name in safe) + safe_regime
    denominator = sum(safe_weights.get(name, 1.0) for name in safe) + 1
    return max(0, min(100, round(numerator / denominator)))


def _is_chase(direction, technical, price_action, zones, price):
    if not technical:
        return False
    rsi = next((item.value for item in technical.indicators if item.name == "RSI14"), 50)
    if direction == TrendDirection.BULLISH:
        near = any(zone.kind == "resistance" and 0 < zone.lower - price <= max(technical.atr, price * .001) for zone in zones)
        return (rsi >= 72 and near) or bool(price_action and price_action.premium_discount == "premium" and rsi >= 75)
    near = any(zone.kind == "support" and 0 < price - zone.upper <= max(technical.atr, price * .001) for zone in zones)
    return (rsi <= 28 and near) or bool(price_action and price_action.premium_discount == "discount" and rsi <= 25)


def _wait(
    symbol, created_at, breakdown, regime, positive, negative, condition,
    profile=None, severity=WaitSeverity.NOT_READY, quality=SetupQuality.B,
    trade_plan_validation=None,
):
    return MarketAnalysis(
        symbol, created_at, Decision.WAIT,
        _overall_confidence(breakdown, regime.confidence, profile.confidence_weights if profile else None),
        regime.regime, breakdown, f"WAIT: {condition}", tuple(positive), tuple(negative),
        waiting_conditions=(condition,), setup_quality=quality, wait_severity=severity,
        trade_plan_validation=trade_plan_validation,
    )


def _no_trade(symbol, created_at, breakdown, regime, negative, condition, profile=None):
    return MarketAnalysis(
        symbol, created_at, Decision.NO_TRADE,
        _overall_confidence(breakdown, regime.confidence, profile.confidence_weights if profile else None),
        regime.regime, breakdown, f"NO TRADE: {condition}", reasons_against=tuple(negative),
        invalidation_conditions=(condition,), setup_quality=SetupQuality.B,
        wait_severity=WaitSeverity.HARD_BLOCK,
    )
