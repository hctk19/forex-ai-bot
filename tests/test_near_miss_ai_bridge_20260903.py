from dataclasses import replace

from market_analyst.app import _near_miss_ai_bridge_candidate
from market_analyst.models import SetupQuality
from market_analyst.signal_safety import assess_signal_safety
from tests.test_setup_watch_ai_throughput import _analysis


def _bridge_analysis():
    base = _analysis(185.7500)
    ctx = dict(base.review_context)
    ctx.update({
        "confirmation_tier": "NORMAL_CONFIRMATION",
        "timeframe_trends": {
            "5m": "bullish", "15m": "bullish", "1h": "bullish",
            "4h": "bullish", "1d": "bearish", "1w": "bearish",
        },
    })
    validation = replace(base.trade_plan_validation, tp_rr_values=(3.0,))
    return replace(
        base,
        confidence=54,
        setup_quality=SetupQuality.A,
        trade_plan_validation=validation,
        review_context=ctx,
    )


def test_borderline_a_rr3_opposing_h1_zone_is_ai_bridge_not_auto_block(monkeypatch):
    monkeypatch.setenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("AI_NEAR_MISS_CONFIDENCE_GRACE", "1")
    assessment = assess_signal_safety(_bridge_analysis())
    codes = {item.split(":", 1)[0] for item in assessment.soft_flags}
    assert assessment.passed is True
    assert assessment.requires_ai_review is True
    assert assessment.hard_blockers == ()
    assert "NEAR_MISS_AI_BRIDGE" in codes
    assert "NEAR_MISS_AI_BRIDGE_CONFIDENCE_HARD_FLOOR" in codes
    assert "NEAR_MISS_AI_BRIDGE_OPPOSING_ZONE_ENTRY" in codes


def test_bridge_candidate_survives_capital_protection_candidate_filter_shape(monkeypatch):
    analysis = _bridge_analysis()
    assessment = assess_signal_safety(analysis)
    ctx = dict(analysis.review_context)
    ctx["signal_safety"] = {
        "passed": assessment.passed,
        "hard_blockers": tuple(assessment.hard_blockers),
        "soft_flags": tuple(assessment.soft_flags),
        "metrics": dict(assessment.metrics),
    }
    analysis = replace(analysis, review_context=ctx)
    monkeypatch.setenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("AI_NEAR_MISS_MIN_CONFIDENCE", "54")
    monkeypatch.setenv("AI_NEAR_MISS_MIN_RR", "2.0")
    assert _near_miss_ai_bridge_candidate(analysis) is True


def test_bridge_stays_closed_below_grace(monkeypatch):
    monkeypatch.setenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("AI_NEAR_MISS_CONFIDENCE_GRACE", "1")
    assessment = assess_signal_safety(replace(_bridge_analysis(), confidence=53))
    assert assessment.passed is False
    assert any(item.startswith("CONFIDENCE_HARD_FLOOR:") for item in assessment.hard_blockers)
