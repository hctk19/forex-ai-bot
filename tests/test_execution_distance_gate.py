"""Post-plan execution-distance safety and diagnostic regressions."""

from __future__ import annotations

import logging
import re
from collections import Counter
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from market_analyst.app import (
    _analysis_gate_audit, _candidate_blocker, _finalize_pending_analyses, _log_near_misses,
    _log_signal_funnel,
)
from market_analyst.assets import get_asset_profile
from market_analyst.context import ContextAssessment
from market_analyst.decision import ExecutionQuality, decide
from market_analyst.execution_distance import (
    EXECUTION_DISTANCE_CODE, MINIMUM_FX_STOP_ATR, MINIMUM_FX_STOP_PIPS,
    assess_execution_distance, minimum_fx_stop_pips_for_atr,
)
from market_analyst.market_regime import RegimeAssessment
from market_analyst.market_structure import (
    LiquiditySweep, MarketStructureAnalysis, StructureBias,
)
from market_analyst.models import (
    Decision, MarketRegime, SetupQuality, Timeframe, TradeIdea,
    TradePlanValidation, TradeTarget,
)
from market_analyst.multi_timeframe import (
    AlignmentState, MultiTimeframeTrend, TrendDirection,
)
from market_analyst.trade_ai import build_trade_review_prompt
from market_analyst.volatility import VolatilityAssessment
from test_trade_plan_and_final_ai_review import _candidate


def _plan(
    symbol: str, *, reference: float, stop_distance: float,
    stop_atr: float, tp1_atr: float, minimum_rr: float = 1.5,
) -> tuple[TradeIdea, TradePlanValidation]:
    setup_atr = stop_distance / stop_atr
    target_distance = setup_atr * tp1_atr
    rr = target_distance / stop_distance
    target = reference + target_distance
    detail = TradeTarget(target, rr, target_distance, tp1_atr, "M15 gerçek direnç", "TP1")
    idea = TradeIdea(
        reference - setup_atr * .05, reference + setup_atr * .05,
        reference - stop_distance, (target,), "Yapısal stop", ("TP1",),
        reference, "M5 kapanmış mum", setup_atr, (detail,),
    )
    validation = TradePlanValidation(
        True, reference, "M5 kapanmış mum", setup_atr,
        stop_distance, stop_atr, stop_distance / reference * 100,
        minimum_rr, (rr,), (), ("Gerçek yapı seviyeleri",),
    )
    return idea, validation


def _assess(symbol: str, idea, validation, *, spread=None):
    return assess_execution_distance(
        symbol, get_asset_profile(symbol), idea, validation, spread=spread,
    )


def _aligned_decision_inputs():
    return {
        "symbol": "GBP/AUD",
        "created_at": datetime(2026, 8, 19, 12, tzinfo=UTC),
        "price": 1.9150,
        "trend": MultiTimeframeTrend(
            "GBP/AUD", AlignmentState.ALIGNED_BULLISH,
            TrendDirection.BULLISH, 90, {}, ("Trend uyumlu.",),
        ),
        "structure": MarketStructureAnalysis(
            Timeframe.H1, StructureBias.BULLISH, (), (), (),
            LiquiditySweep.NONE, ("Yükseliş yapısı.",),
        ),
        "regime": RegimeAssessment(MarketRegime.STRONG_TREND, 80, ("Trend",)),
        "context": ContextAssessment(50, 50, (), (), (), ()),
        "execution": ExecutionQuality(90, True, True),
        "profile": get_asset_profile("GBP/AUD"),
    }


def _audit(analysis):
    return analysis.review_context["decision_gate_audit"]


def _assert_monotonic_pipeline_audit(audit):
    """A passed stage cannot occur after the first real block/not-evaluated stage."""
    order = (
        "volatility", "execution", "trend", "structure", "price_action",
        "correlation", "stop", "targets", "min_rr", "execution_distance",
        "quality",
    )
    terminal = False
    for name in order:
        status = audit[name]
        assert status in {"PASS", "BLOCK", "NOT_EVALUATED"}
        assert not (terminal and status == "PASS")
        terminal = terminal or status != "PASS"


def test_gbpaud_6_9_pip_0_70_atr_is_wait_before_ai_or_telegram():
    idea, validation = _plan(
        "GBP/AUD", reference=1.91497, stop_distance=.00069,
        stop_atr=.70, tp1_atr=1.60,
    )
    profile = get_asset_profile("GBP/AUD")
    trend = MultiTimeframeTrend(
        "GBP/AUD", AlignmentState.ALIGNED_BULLISH,
        TrendDirection.BULLISH, 90, {}, ("Trend uyumlu.",),
    )
    structure = MarketStructureAnalysis(
        Timeframe.H1, StructureBias.BULLISH, (), (), (),
        LiquiditySweep.NONE, ("Yükseliş yapısı.",),
    )
    classifier = Mock(side_effect=AssertionError("quality must not run after distance block"))
    with patch("market_analyst.decision.build_trade_plan", return_value=(idea, validation)), \
         patch("market_analyst.decision.classify_setup_quality", classifier):
        result = decide(
            symbol="GBP/AUD", created_at=datetime(2026, 8, 19, 12, tzinfo=UTC),
            price=1.91497, trend=trend, structure=structure,
            regime=RegimeAssessment(MarketRegime.STRONG_TREND, 80, ("Trend",)),
            context=ContextAssessment(50, 50, (), (), (), ()),
            execution=ExecutionQuality(90, True, True), profile=profile,
            setup_atr=validation.setup_atr,
        )

    assert result.decision == Decision.WAIT and result.trade_idea is None
    assert result.trade_plan_validation is not None
    assert result.trade_plan_validation.is_valid is False
    assert _candidate_blocker(result) == "EXECUTION_DISTANCE"
    reason = result.waiting_conditions[0]
    assert "6.9 pip" in reason and "0.70 ATR" in reason
    assert "volatiliteye göre gerekli minimum" in reason
    assert f"{MINIMUM_FX_STOP_ATR:.2f} ATR" in reason
    assert EXECUTION_DISTANCE_CODE in result.trade_plan_validation.problems[0]
    audit = _audit(result)
    assert all(
        audit[name] == "PASS"
        for name in (
            "volatility", "execution", "trend", "structure", "price_action",
            "correlation", "stop", "targets", "min_rr",
        )
    )
    assert audit["execution_distance"] == "BLOCK"
    assert audit["quality"] == "NOT_EVALUATED"
    _assert_monotonic_pipeline_audit(audit)
    classifier.assert_not_called()

    reviewer = Mock()
    counts = Counter()
    quality_counts = {"A+": 0, "A": 0, "B": 0}
    pending = [{
        "profile": profile, "analysis": result,
        "news_macro": SimpleNamespace(narrative="Bağlam"),
        "now": datetime(2026, 8, 19, 12, tzinfo=UTC),
    }]
    with patch("market_analyst.app._notify") as notify:
        pipeline = _finalize_pending_analyses(
            pending, reviewer=reviewer, researcher=None,
            ai_required=True, web_required=True, memory=Mock(),
            cooldown=Mock(), counts=counts, quality_counts=quality_counts,
        )
    reviewer.review_candidate.assert_not_called()
    notify.assert_not_called()
    assert pipeline["deterministic_actionable"] == 0
    assert pipeline["telegram_attempted"] == 0


def test_fx_10_pip_0_90_atr_blocks_at_shared_strict_floor():
    idea, validation = _plan(
        "GBP/AUD", reference=1.9150, stop_distance=.0010,
        stop_atr=.90, tp1_atr=1.80,
    )
    assessment = _assess("GBP/AUD", idea, validation)
    assert assessment.passed is False
    assert "1.00 ATR" in assessment.reason
    assert assessment.stop_distance_units == pytest.approx(10.0)


def test_jpy_pair_uses_point_zero_one_pip_conversion():
    idea, validation = _plan(
        "USD/JPY", reference=150.0, stop_distance=.10,
        stop_atr=1.00, tp1_atr=1.80,
    )
    assessment = _assess("USD/JPY", idea, validation)
    assert assessment.passed is True
    assert assessment.distance_unit == "pip"
    assert assessment.stop_distance_units == pytest.approx(10.0)


def test_tp1_below_one_atr_blocks_without_moving_target():
    idea, validation = _plan(
        "NAS100", reference=20_000, stop_distance=50,
        stop_atr=.50, tp1_atr=.80,
    )
    original_target = idea.targets[0]
    assessment = _assess("NAS100", idea, validation)
    assert assessment.passed is False
    assert assessment.tp1_distance_atr == pytest.approx(.80)
    assert "minimum 0.90 ATR" in assessment.reason
    assert idea.targets[0] == original_target


def test_strict_index_micro_target_at_point_93_atr_passes_distance_gate():
    idea, validation = _plan(
        "GER40", reference=26_333.75, stop_distance=17.72,
        stop_atr=.52, tp1_atr=.93, minimum_rr=1.6,
    )
    assessment = _assess("GER40", idea, validation)
    assert validation.tp_rr_values[0] >= validation.minimum_rr
    assert assessment.passed is True


def test_tp1_above_one_atr_and_valid_rr_passes_distance_gate():
    idea, validation = _plan(
        "NAS100", reference=20_000, stop_distance=50,
        stop_atr=.60, tp1_atr=1.10,
    )
    assessment = _assess("NAS100", idea, validation)
    assert validation.tp_rr_values[0] >= validation.minimum_rr
    assert assessment.passed is True


def test_real_spread_requires_three_times_stop_clearance():
    idea, validation = _plan(
        "GBP/AUD", reference=1.9150, stop_distance=.0010,
        stop_atr=1.00, tp1_atr=1.80,
    )
    assessment = _assess("GBP/AUD", idea, validation, spread=.0004)
    assert assessment.passed is False
    assert assessment.spread_multiple == pytest.approx(2.5)


def test_trend_alignment_block_keeps_earlier_execution_gate_passed():
    inputs = _aligned_decision_inputs()
    inputs["trend"] = MultiTimeframeTrend(
        "GBP/AUD", AlignmentState.INSUFFICIENT_DATA,
        TrendDirection.BULLISH, 0, {}, ("Veri yetersiz.",),
    )
    result = decide(**inputs)
    audit = _audit(result)
    assert result.decision == Decision.WAIT
    assert audit["volatility"] == "PASS"
    assert audit["execution"] == "PASS"
    assert audit["trend"] == "BLOCK"
    assert _analysis_gate_audit(result, "TREND_ALIGNMENT") == audit
    _assert_monotonic_pipeline_audit(audit)


def test_volatility_block_does_not_count_execution_as_passed():
    inputs = _aligned_decision_inputs()
    inputs["volatility"] = VolatilityAssessment(
        1.0, 99, "anomaly", False, False, False, True, False, True, 0,
        ("Veri anomalisi.",),
    )
    result = decide(**inputs)
    audit = _audit(result)
    assert result.decision == Decision.NO_TRADE
    assert audit["volatility"] == "BLOCK"
    assert audit["execution"] == "NOT_EVALUATED"
    _assert_monotonic_pipeline_audit(audit)


def test_explicitly_closed_market_is_blocked_before_trade_plan():
    inputs = _aligned_decision_inputs()
    inputs["execution"] = ExecutionQuality(
        90, True, True, provider="ig_stream", market_open=False,
    )
    with patch("market_analyst.decision.build_trade_plan") as planner:
        result = decide(**inputs)
    assert result.decision == Decision.NO_TRADE
    assert "Piyasa kapalı" in result.invalidation_conditions[0]
    assert _audit(result)["execution"] == "BLOCK"
    planner.assert_not_called()


def test_quality_block_has_passed_every_prior_real_funnel_gate():
    idea, validation = _plan(
        "GBP/AUD", reference=1.9150, stop_distance=.0010,
        stop_atr=1.00, tp1_atr=1.80,
    )
    with patch("market_analyst.decision.build_trade_plan", return_value=(idea, validation)), \
         patch("market_analyst.decision.classify_setup_quality", return_value=SetupQuality.B):
        result = decide(**_aligned_decision_inputs())
    audit = _audit(result)
    assert result.decision == Decision.WAIT
    assert all(
        audit[name] == "PASS"
        for name in (
            "volatility", "execution", "trend", "structure", "price_action",
            "correlation", "stop", "targets", "min_rr", "execution_distance",
        )
    )
    assert audit["quality"] == "BLOCK"
    _assert_monotonic_pipeline_audit(audit)


def test_funnel_uses_sequential_per_candidate_gate_passes(caplog):
    actionable = _candidate(Decision.BUY)
    distance_wait_idea, distance_wait_validation = _plan(
        "GBP/AUD", reference=1.91497, stop_distance=.00069,
        stop_atr=.70, tp1_atr=1.60,
    )
    distance_wait = SimpleNamespace(
        asset="GBP/AUD", decision=Decision.WAIT, setup_quality=SetupQuality.B,
        confidence=70, trade_plan_validation=distance_wait_validation,
    )
    trend_wait = SimpleNamespace(
        asset="USD/JPY", decision=Decision.WAIT, setup_quality=SetupQuality.B,
        confidence=65, trade_plan_validation=None,
    )
    pending = [
        {"raw_direction": "BUY", "analysis": actionable, "diagnostic": None,
         "gate_audit": {name: "PASS" for name in (
             "volatility", "execution", "trend", "structure", "price_action",
             "correlation", "stop", "targets", "min_rr", "execution_distance", "quality",
         )}},
        {"raw_direction": "SELL", "analysis": trend_wait,
         "diagnostic": {"blocked_at": "TREND_ALIGNMENT"},
         "gate_audit": {
             "volatility": "PASS", "execution": "PASS", "trend": "BLOCK",
             "structure": "NOT_EVALUATED", "price_action": "NOT_EVALUATED",
             "correlation": "NOT_EVALUATED", "stop": "NOT_EVALUATED",
             "targets": "NOT_EVALUATED", "min_rr": "NOT_EVALUATED",
             "execution_distance": "NOT_EVALUATED", "quality": "NOT_EVALUATED",
         }},
        {"raw_direction": "BUY", "analysis": distance_wait,
         "diagnostic": {"blocked_at": "EXECUTION_DISTANCE"},
         "gate_audit": {
             "volatility": "PASS", "execution": "PASS", "trend": "PASS",
             "structure": "PASS", "price_action": "PASS", "correlation": "PASS",
             "stop": "PASS", "targets": "PASS", "min_rr": "PASS",
             "execution_distance": "BLOCK", "quality": "NOT_EVALUATED",
         }},
    ]
    blockers = {"TREND_ALIGNMENT": 1, "EXECUTION_DISTANCE": 1, "NO_DIRECTION": 0}
    with caplog.at_level(logging.INFO):
        _log_signal_funnel(pending, blockers, {"A+": 99, "A": 99, "B": 99})
    line = next(
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("SIGNAL_FUNNEL")
    )
    assert "trend_pass=2" in line
    assert "structure_pass=2" in line and "correlation_pass=2" in line
    assert "rr_pass=2" in line and "execution_distance_pass=1" in line
    assert "quality_pass=1" in line
    assert "quality_A_plus=1" in line and "quality_B=0" in line
    assert "deterministic_actionable=1" in line
    sequential = (
        "volatility_pass", "execution_pass", "trend_pass", "structure_pass",
        "price_action_pass", "correlation_pass", "stop_pass", "target_pass",
        "rr_pass", "execution_distance_pass", "quality_pass",
    )
    values = [int(re.search(rf"{name}=(\d+)", line).group(1)) for name in sequential]
    assert values == sorted(values, reverse=True)


def test_execution_distance_near_miss_telemetry_has_real_metrics(caplog):
    _idea, validation = _plan(
        "GBP/AUD", reference=1.91497, stop_distance=.00069,
        stop_atr=.70, tp1_atr=1.60,
    )
    blocked = SimpleNamespace(
        asset="GBP/AUD", setup_quality=SetupQuality.B, confidence=70,
        trade_plan_validation=validation, decision=Decision.WAIT,
    )
    with caplog.at_level(logging.INFO):
        _log_near_misses([{
            "raw_direction": "BUY", "analysis": blocked,
            "diagnostic": {"blocked_at": "EXECUTION_DISTANCE"},
        }])
    assert "first_blocker=EXECUTION_DISTANCE | failed_gate_count=1" in caplog.text
    assert "stop_distance_pips=6.9" in caplog.text
    assert "stop_distance_atr=0.7" in caplog.text
    assert "tp1_distance_atr=1.6" in caplog.text


def test_trade_ai_prompt_forbids_unnamed_level_invention():
    prompt = build_trade_review_prompt({"deterministic_levels": [1.0, 2.0]})
    assert "Do not invent or infer unnamed support/resistance levels." in prompt


def test_adaptive_fx_stop_floor_scales_below_legacy_8_pips_in_quiet_major():
    setup_atr = 0.00025858399002030277  # AUD/USD runtime evidence: ~2.59 pip M5 ATR
    floor = minimum_fx_stop_pips_for_atr("AUD/USD", setup_atr)
    atr_pips = setup_atr / 0.0001
    assert atr_pips <= floor < MINIMUM_FX_STOP_PIPS
    assert floor <= atr_pips * 2.25 + 1e-9


def test_adaptive_fx_stop_floor_keeps_atr_floor_when_volatility_is_high():
    setup_atr = 0.0010  # 10 pip ATR
    floor = minimum_fx_stop_pips_for_atr("EUR/USD", setup_atr)
    assert floor >= 10.0
