from dataclasses import replace

from market_analyst.models import PriceZone, SetupQuality, Timeframe
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.signal_safety import assess_signal_safety
from market_analyst.trade_plan import build_trade_plan
from tests.test_setup_watch_ai_throughput import _analysis


def test_a_quality_normal_confirmation_h1_zone_extreme_mtf_goes_to_ai(monkeypatch):
    monkeypatch.setenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true")
    base = _analysis(185.7500)
    ctx = dict(base.review_context)
    ctx.update({
        "confirmation_tier": "NORMAL_CONFIRMATION",
        "trend_dominant_weight": 95,
        "trend_opposing_weight": 0,
        "timeframe_trends": {
            "5m": "neutral", "15m": "bullish", "1h": "bullish",
            "4h": "bullish", "1d": "bullish", "1w": "bullish",
        },
    })
    validation = replace(base.trade_plan_validation, minimum_rr=1.15, tp_rr_values=(1.24,))
    analysis = replace(
        base, setup_quality=SetupQuality.A, confidence=64,
        trade_plan_validation=validation, review_context=ctx,
    )
    assessment = assess_signal_safety(analysis)
    codes = {x.split(":", 1)[0] for x in assessment.soft_flags}
    assert assessment.passed is True
    assert assessment.requires_ai_review is True
    assert "NEAR_MISS_AI_BRIDGE_OPPOSING_ZONE_ENTRY" in codes


def test_normal_confirmation_bridge_stays_closed_when_mtf_not_extreme(monkeypatch):
    monkeypatch.setenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true")
    base = _analysis(185.7500)
    ctx = dict(base.review_context)
    ctx.update({
        "confirmation_tier": "NORMAL_CONFIRMATION",
        "trend_dominant_weight": 70,
        "trend_opposing_weight": 10,
        "timeframe_trends": {
            "5m": "neutral", "15m": "bullish", "1h": "bullish",
            "4h": "bullish", "1d": "bullish", "1w": "bullish",
        },
    })
    analysis = replace(base, setup_quality=SetupQuality.A, review_context=ctx)
    assessment = assess_signal_safety(analysis)
    assert any(x.startswith("OPPOSING_ZONE_ENTRY:") for x in assessment.hard_blockers)


def _zone(label, lower, upper, timeframe, strength=65):
    return PriceZone(label, lower, upper, timeframe, "resistance", strength, "regression")


def test_strong_setup_can_bypass_near_broken_retest_to_valid_m15_target(monkeypatch):
    monkeypatch.setenv("SCALP_MIN_RR_FLOOR", "1.15")
    # BUY @100, stop @99 => 1R. A strength-75 broken-retest at 0.50R must not
    # hide the later 1.30R M15 target when the caller has already authorized
    # the strong-setup bypass path.
    entry = PriceZone("Pivot destek", 98.8, 99.0, Timeframe.M15, "support", 65, "regression")
    targets = (
        _zone("Kırılmış pivot retest direnç", 100.5, 100.6, Timeframe.M5, 75),
        _zone("Pivot direnç", 101.7, 101.8, Timeframe.M15, 65),
    )
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(entry,), target_zones=targets,
        setup_atr=1.0, minimum_rr=1.5, audit_symbol="REGRESSION",
        allow_isolated_m5_bypass=True, scalp_target_mode=True,
        allow_scalp_continuation_target=False,
    )
    assert idea is not None
    assert validation.is_valid
    assert validation.tp_rr_values[0] >= 1.15
    assert idea.targets[0] == 101.7


def test_strength75_ordinary_pivot_still_blocks_farther_target(monkeypatch):
    monkeypatch.setenv("SCALP_MIN_RR_FLOOR", "1.15")
    entry = PriceZone("Pivot destek", 98.8, 99.0, Timeframe.M15, "support", 65, "regression")
    targets = (
        _zone("Pivot direnç", 100.5, 100.6, Timeframe.M5, 75),
        _zone("Pivot direnç", 101.7, 101.8, Timeframe.M15, 65),
    )
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(entry,), target_zones=targets,
        setup_atr=1.0, minimum_rr=1.5, audit_symbol="REGRESSION",
        allow_isolated_m5_bypass=True, scalp_target_mode=True,
        allow_scalp_continuation_target=False,
    )
    assert idea is None
    assert not validation.is_valid


def test_a_plus_runtime_dict_timeframe_payload_h1_zone_goes_to_ai(monkeypatch):
    """Regression for the real Render review_context shape seen on AUD/CHF."""
    monkeypatch.setenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true")
    base = _analysis(185.7500)
    ctx = dict(base.review_context)
    def trend(direction):
        return {"direction": direction, "score": 100, "price": 1.0}
    ctx.update({
        "confirmation_tier": "STRONG_CONFIRMATION",
        "trend_dominant_weight": 100,
        "trend_opposing_weight": 0,
        "timeframe_trends": {
            "5m": trend("bullish"), "15m": trend("bullish"),
            "1h": trend("bullish"), "4h": trend("bullish"),
            "1d": trend("bullish"), "1w": trend("bullish"),
        },
    })
    validation = replace(base.trade_plan_validation, minimum_rr=1.15, tp_rr_values=(1.20,))
    analysis = replace(
        base, setup_quality=SetupQuality.A_PLUS, confidence=67,
        trade_plan_validation=validation, review_context=ctx,
    )
    assessment = assess_signal_safety(analysis)
    codes = {x.split(":", 1)[0] for x in assessment.soft_flags}
    assert assessment.hard_blockers == ()
    assert assessment.passed is True
    assert assessment.requires_ai_review is True
    assert "NEAR_MISS_AI_BRIDGE_OPPOSING_ZONE_ENTRY" in codes


def test_runtime_dict_timeframe_payload_opposing_h4_remains_blocked(monkeypatch):
    monkeypatch.setenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true")
    base = _analysis(185.7500)
    ctx = dict(base.review_context)
    def trend(direction):
        return {"direction": direction, "score": 100}
    ctx.update({
        "confirmation_tier": "STRONG_CONFIRMATION",
        "trend_dominant_weight": 95,
        "trend_opposing_weight": 0,
        "timeframe_trends": {
            "5m": trend("bullish"), "15m": trend("bullish"),
            "1h": trend("bullish"), "4h": trend("bearish"),
        },
    })
    validation = replace(base.trade_plan_validation, minimum_rr=1.15, tp_rr_values=(1.20,))
    analysis = replace(
        base, setup_quality=SetupQuality.A_PLUS, confidence=67,
        trade_plan_validation=validation, review_context=ctx,
    )
    assessment = assess_signal_safety(analysis)
    assert any(x.startswith("OPPOSING_ZONE_ENTRY:") for x in assessment.hard_blockers)
