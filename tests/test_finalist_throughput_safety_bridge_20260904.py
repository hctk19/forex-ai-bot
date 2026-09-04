from dataclasses import replace

from market_analyst.app import _select_ai_review_candidate
from market_analyst.models import SetupQuality
from market_analyst.signal_safety import assess_signal_safety
from tests.test_setup_watch_ai_throughput import _analysis


def _a_plus_neutral_scalp(reference=185.7500, confidence=72):
    base = _analysis(reference)
    ctx = dict(base.review_context)
    ctx.update({
        "confirmation_tier": "STRONG_CONFIRMATION",
        "trend_opposing_weight": 0,
        "timeframe_trends": {
            "5m": "neutral", "15m": "neutral", "1h": "bullish",
            "4h": "bullish", "1d": "bullish", "1w": "bullish",
        },
    })
    validation = replace(base.trade_plan_validation, minimum_rr=1.30, tp_rr_values=(1.35,))
    return replace(
        base, confidence=confidence, setup_quality=SetupQuality.A_PLUS,
        trade_plan_validation=validation, review_context=ctx,
    )


def test_a_plus_strong_neutral_m5_m15_h1_aligned_opposing_zone_goes_to_ai(monkeypatch):
    monkeypatch.setenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true")
    assessment = assess_signal_safety(_a_plus_neutral_scalp())
    codes = {x.split(":", 1)[0] for x in assessment.soft_flags}
    assert assessment.hard_blockers == ()
    assert assessment.passed is True
    assert assessment.requires_ai_review is True
    assert "NEAR_MISS_AI_BRIDGE_OPPOSING_ZONE_ENTRY" in codes


def test_neutral_scalp_bridge_does_not_open_with_opposing_h4(monkeypatch):
    monkeypatch.setenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true")
    a = _a_plus_neutral_scalp()
    ctx = dict(a.review_context)
    ctx["timeframe_trends"] = dict(ctx["timeframe_trends"], **{"4h": "bearish"})
    assessment = assess_signal_safety(replace(a, review_context=ctx))
    assert any(x.startswith("OPPOSING_ZONE_ENTRY:") for x in assessment.hard_blockers)


def test_finalist_selection_prefers_higher_confidence_a_plus_over_fewer_soft_flags():
    strong = _a_plus_neutral_scalp(confidence=72)
    weak = _a_plus_neutral_scalp(confidence=65)
    strong_ctx = dict(strong.review_context)
    weak_ctx = dict(weak.review_context)
    strong_ctx["signal_safety"] = {"soft_flags": ("A:x", "B:y", "C:z")}
    weak_ctx["signal_safety"] = {"soft_flags": ("A:x",)}
    strong = replace(strong, asset="AUD/USD", review_context=strong_ctx)
    weak = replace(weak, asset="AUS200", review_context=weak_ctx)
    items = [{"analysis": weak}, {"analysis": strong}]
    assert _select_ai_review_candidate(items)["analysis"].asset == "AUD/USD"
