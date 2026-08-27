"""Stdlib regressions for the controlled price-action AI review path."""

from __future__ import annotations

from datetime import UTC, datetime

from market_analyst.context import ContextAssessment
from market_analyst.decision import ExecutionQuality, decide
from market_analyst.market_regime import RegimeAssessment
from market_analyst.market_structure import (
    LiquiditySweep, MarketStructureAnalysis, StructureBias,
)
from market_analyst.models import (
    Decision, MarketRegime, PriceZone, SetupQuality, Timeframe, WaitSeverity,
)
from market_analyst.multi_timeframe import (
    AlignmentState, MultiTimeframeTrend, TimeframeTrend, TrendDirection,
)
from market_analyst.price_action import PriceActionAssessment, PriceActionSignal
from market_analyst.signal_safety import assess_signal_safety
from market_analyst.technical_evidence import (
    AdxState, EvidenceDirection, TechnicalAssessment,
)


def _analysis(price_action: PriceActionAssessment, *, adx: float = 35.0):
    direction = TrendDirection.BULLISH
    assessments = {
        timeframe: TimeframeTrend(
            timeframe, direction, 80, 100.0, 101.0, 99.0, "fixture",
        )
        for timeframe in Timeframe
    }
    trend = MultiTimeframeTrend(
        "AUD/CHF", AlignmentState.ALIGNED_BULLISH, direction, 90,
        assessments, ("fixture",),
    )
    structure = MarketStructureAnalysis(
        Timeframe.H1, StructureBias.BULLISH, (), (),
        (
            PriceZone(
                "support", 98.8, 99.3, Timeframe.M15, "support", 85,
                "fixture",
            ),
            PriceZone(
                "resistance", 104.0, 106.0, Timeframe.M15,
                "resistance", 85, "fixture",
            ),
        ),
        LiquiditySweep.NONE, ("fixture",),
    )
    technical = TechnicalAssessment(
        (), 75, 5, 80, 1.0, 1.0, adx, adx - 5, 5 / 3,
        AdxState.STRONG_RISING, ("fixture",),
    )
    return decide(
        symbol="AUD/CHF",
        created_at=datetime(2026, 8, 27, 3, tzinfo=UTC),
        price=100.0,
        trend=trend,
        structure=structure,
        regime=RegimeAssessment(MarketRegime.STRONG_TREND, 85, ("fixture",)),
        context=ContextAssessment(80, 80, (), (), (), ()),
        execution=ExecutionQuality(90, True, True),
        technical=technical,
        price_action=price_action,
        setup_atr=1.0,
    )


def _moderate(kind: str = "false_breakout") -> PriceActionAssessment:
    return PriceActionAssessment(
        (
            PriceActionSignal(
                kind, EvidenceDirection.BEARISH, 75, "isolated contradiction",
            ),
            PriceActionSignal(
                "corrective_move", EvidenceDirection.BULLISH, 50,
                "supporting move",
            ),
        ),
        25, 38, 38, "discount", ("fixture",),
    )


def test_moderate_isolated_false_breakout_reaches_mandatory_ai_review():
    analysis = _analysis(_moderate())
    safety = assess_signal_safety(analysis)

    assert analysis.decision == Decision.BUY
    assert analysis.setup_quality == SetupQuality.A
    assert analysis.review_context["price_action_rejection_ai_path"] is True
    assert analysis.review_context["price_action_rejection_ai_reason"] == (
        "ISOLATED_FALSE_BREAKOUT_WITH_STRICT_MTF_AND_ADX"
    )
    assert "PRICE_ACTION_FALSE_BREAKOUT_AI_REVIEW" in (
        analysis.review_context["decision_soft_penalties"]
    )
    assert safety.passed
    assert safety.requires_ai_review
    assert any(
        item.startswith("PRICE_ACTION_FALSE_BREAKOUT_CONFLICT:")
        for item in safety.soft_flags
    )


def test_rejection_wick_backward_compatibility_is_preserved():
    analysis = _analysis(_moderate("rejection_wick"))
    assert analysis.decision == Decision.BUY
    assert "PRICE_ACTION_REJECTION_AI_REVIEW" in (
        analysis.review_context["decision_soft_penalties"]
    )


def test_severe_score_gap_stays_hard_blocked():
    severe = PriceActionAssessment(
        _moderate().signals, 6, 52, 52, "discount", ("fixture",),
    )
    analysis = _analysis(severe)
    assert analysis.decision == Decision.WAIT
    assert analysis.wait_severity == WaitSeverity.HARD_BLOCK
    assert analysis.review_context["price_action_rejection_ai_reason"] == (
        "PRICE_ACTION_SUPPORT_TOO_LOW"
    )


def test_structural_break_and_low_adx_stay_hard_blocked():
    structural = PriceActionAssessment(
        (
            PriceActionSignal(
                "CHOCH", EvidenceDirection.BEARISH, 80,
                "structural contradiction",
            ),
            PriceActionSignal(
                "corrective_move", EvidenceDirection.BULLISH, 50,
                "supporting move",
            ),
        ),
        25, 40, 40, "discount", ("fixture",),
    )
    structural_analysis = _analysis(structural)
    weak_adx_analysis = _analysis(_moderate(), adx=24.0)

    assert structural_analysis.decision == Decision.WAIT
    assert structural_analysis.wait_severity == WaitSeverity.HARD_BLOCK
    assert structural_analysis.review_context["price_action_rejection_ai_reason"] == (
        "STRUCTURAL_PRICE_ACTION_CONTRADICTION"
    )
    assert weak_adx_analysis.decision == Decision.WAIT
    assert weak_adx_analysis.review_context["price_action_rejection_ai_reason"] == (
        "ADX_CONFIRMATION_REQUIRED"
    )


if __name__ == "__main__":
    tests = (
        test_moderate_isolated_false_breakout_reaches_mandatory_ai_review,
        test_rejection_wick_backward_compatibility_is_preserved,
        test_severe_score_gap_stays_hard_blocked,
        test_structural_break_and_low_adx_stay_hard_blocked,
    )
    for test in tests:
        test()
    print(f"{len(tests)}/{len(tests)} controlled price-action tests passed")
