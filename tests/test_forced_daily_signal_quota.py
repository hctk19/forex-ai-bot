from __future__ import annotations

from datetime import UTC, datetime

from market_analyst.app import _apply_forced_daily_signal_quota
from market_analyst.models import (
    ConfidenceBreakdown,
    Decision,
    MarketAnalysis,
    MarketRegime,
    SetupQuality,
    TargetBreakoutWatchPlan,
    Timeframe,
    TradePlanValidation,
    WaitSeverity,
)


class _Memory:
    def __init__(self, count=0, rejected=()):
        self.count = count
        self.rejected = set(rejected)

    def daily_signal_count(self, now, *, timezone_offset_hours=3):
        return self.count

    def recent_ai_rejected_symbols(self, now, *, lookback_minutes=90):
        return set(self.rejected)


def _pending(symbol="EUR/SEK"):
    watch = TargetBreakoutWatchPlan(
        zone_lower=11.1247,
        zone_upper=11.1268,
        zone_timeframe=Timeframe.M15,
        zone_label="Pivot direnç",
        zone_kind="resistance",
        zone_strength=65,
        breakout_buffer=0.0006,
        farther_target_price=11.1380,
        farther_target_rr=2.46,
    )
    validation = TradePlanValidation(
        is_valid=False,
        reference_price=11.1220,
        reference_price_source="M5 kapanmış mum",
        setup_atr=0.0065,
        stop_distance=0.0065,
        stop_atr_multiple=1.0,
        stop_percent=0.058,
        minimum_rr=1.5,
        tp_rr_values=(0.43,),
        problems=("Gerçek karşıt bölge minimum risk/getiri oranını sağlamıyor.",),
        target_breakout_watch=watch,
    )
    audit = {
        "volatility": "PASS",
        "execution": "PASS",
        "trend": "PASS",
        "structure": "PASS",
        "price_action": "PASS",
        "correlation": "PASS",
        "stop": "PASS",
        "targets": "PASS",
        "min_rr": "BLOCK",
        "execution_distance": "NOT_EVALUATED",
        "quality": "NOT_EVALUATED",
    }
    context = {
        "trend_path": "STRICT",
        "trend_alignment_score": 100,
        "trend_dominant_weight": 85,
        "trend_opposing_weight": 0,
        "confirmation_tier": "STRONG_CONFIRMATION",
        "confirmation_contradictions": 0,
        "regime_gate_actual": "strong_trend",
        "price_action_contradiction": False,
        "decision_gate_audit": audit,
    }
    analysis = MarketAnalysis(
        asset=symbol,
        created_at=datetime(2026, 8, 31, 14, tzinfo=UTC),
        decision=Decision.WAIT,
        confidence=72,
        regime=MarketRegime.STRONG_TREND,
        confidence_breakdown=ConfidenceBreakdown(
            technical=80, macro=50, news=50, liquidity=55, trend=100,
            execution=70, structure=75, volatility=70, correlation=50,
            session=80,
        ),
        summary="Yakın hedef RR yetersiz.",
        setup_quality=SetupQuality.B,
        wait_severity=WaitSeverity.HARD_BLOCK,
        waiting_conditions=("Minimum RR beklenmeli.",),
        trade_plan_validation=validation,
        review_context=context,
    )
    return [{
        "analysis": analysis,
        "raw_direction": "BUY",
        "diagnostic": {
            "blocked_at": "MIN_RR",
            "market_open": True,
            "data_fresh": True,
        },
        "gate_audit": audit,
    }]


def test_quota_promotes_best_low_rr_candidate(monkeypatch):
    monkeypatch.setenv("FORCED_DAILY_SIGNAL_TARGET", "5")
    pending = _pending()

    promoted = _apply_forced_daily_signal_quota(
        pending, memory=_Memory(count=0), now=datetime(2026, 8, 31, 14, tzinfo=UTC),
    )

    analysis = pending[0]["analysis"]
    assert promoted == 1
    assert analysis.decision == Decision.BUY
    assert analysis.setup_quality == SetupQuality.A_PLUS
    assert analysis.trade_plan_validation.is_valid is True
    assert analysis.trade_plan_validation.minimum_rr == 1.5
    assert analysis.trade_plan_validation.tp_rr_values[0] >= 1.5
    assert analysis.review_context["forced_daily_quota"] is True
    assert analysis.review_context["signal_safety"]["requires_ai_review"] is True


def test_quota_stops_after_daily_target(monkeypatch):
    monkeypatch.setenv("FORCED_DAILY_SIGNAL_TARGET", "5")
    pending = _pending()
    promoted = _apply_forced_daily_signal_quota(
        pending, memory=_Memory(count=5), now=datetime(2026, 8, 31, 14, tzinfo=UTC),
    )
    assert promoted == 0
    assert pending[0]["analysis"].decision == Decision.WAIT


def test_recent_ai_rejection_rotates_candidate(monkeypatch):
    monkeypatch.setenv("FORCED_DAILY_SIGNAL_TARGET", "5")
    pending = _pending("EUR/SEK")
    promoted = _apply_forced_daily_signal_quota(
        pending,
        memory=_Memory(count=0, rejected={"EUR/SEK"}),
        now=datetime(2026, 8, 31, 14, tzinfo=UTC),
    )
    assert promoted == 0
    assert pending[0]["analysis"].decision == Decision.WAIT


def test_stale_candidate_is_never_forced(monkeypatch):
    monkeypatch.setenv("FORCED_DAILY_SIGNAL_TARGET", "5")
    pending = _pending()
    pending[0]["diagnostic"]["data_fresh"] = False
    promoted = _apply_forced_daily_signal_quota(
        pending, memory=_Memory(count=0), now=datetime(2026, 8, 31, 14, tzinfo=UTC),
    )
    assert promoted == 0
    assert pending[0]["analysis"].decision == Decision.WAIT
