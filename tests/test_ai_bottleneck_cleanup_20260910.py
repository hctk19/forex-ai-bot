from dataclasses import replace
from datetime import UTC, datetime

from market_analyst.decision import assess_trend_path_directions, TrendPath
from market_analyst.memory import AnalysisMemory
from market_analyst.models import SetupQuality, Timeframe, TradeAIReview, TradeAIVerdict
from market_analyst.multi_timeframe import TrendDirection
from tests.test_openai_cost_gateway import _candidate


def _review(verdict=TradeAIVerdict.REJECT):
    return TradeAIReview(
        verdict, 82, "review", "reason", "technical", "structure", "levels",
        "macro", "risk", (), True, True, "gpt-5.6-luna", datetime.now(UTC), True,
        timing="AVOID" if verdict == TradeAIVerdict.REJECT else "ENTER_NOW",
        evidence_balance="MIXED", data_quality_acceptable=True,
        event_risk_acceptable=True, correlation_consistent=True,
        session_execution_acceptable=True,
    )


def _dedup_candidate(confidence=74, tier="NORMAL_CONFIRMATION", bos=False):
    base = _candidate("BRENT", confidence, SetupQuality.A_PLUS)
    context = {
        "confirmation_tier": tier,
        "trend_path": "STRICT",
        "market_structure": {"bias": "bullish", "bos": bos},
        "price_action": {"signals": ["BOS"] if bos else []},
    }
    return replace(base, review_context=context)


def test_ai_rejection_dedup_blocks_only_materially_unchanged_setup(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    first = _dedup_candidate()
    memory.record_ai_review(first, _review(), final_decision="WAIT")
    now = first.created_at

    assert memory.recent_ai_rejection_matches(
        first, now=now, lookback_minutes=30, atr_tolerance=0.35,
    ) is True

    stronger = _dedup_candidate(confidence=79)
    assert memory.recent_ai_rejection_matches(
        stronger, now=now, lookback_minutes=30, atr_tolerance=0.35,
    ) is False

    new_bos = _dedup_candidate(bos=True)
    assert memory.recent_ai_rejection_matches(
        new_bos, now=now, lookback_minutes=30, atr_tolerance=0.35,
    ) is False

    stronger_tier = _dedup_candidate(tier="STRONG_CONFIRMATION")
    assert memory.recent_ai_rejection_matches(
        stronger_tier, now=now, lookback_minutes=30, atr_tolerance=0.35,
    ) is False


def test_scalp_h1_m15_primary_path_treats_h4_d1_w1_as_context(monkeypatch):
    monkeypatch.setenv("SCALP_H1_M15_PRIMARY_TREND_ENABLED", "true")
    monkeypatch.setenv("SCALP_H1_M15_MIN_DOMINANT_WEIGHT", "25")
    monkeypatch.setenv("SCALP_H1_M15_MAX_OPPOSING_WEIGHT", "50")
    directions = {
        Timeframe.M5: TrendDirection.NEUTRAL,
        Timeframe.M15: TrendDirection.BEARISH,
        Timeframe.H1: TrendDirection.BEARISH,
        Timeframe.H4: TrendDirection.NEUTRAL,
        Timeframe.DAILY: TrendDirection.BULLISH,
        Timeframe.WEEKLY: TrendDirection.BULLISH,
    }
    result = assess_trend_path_directions(directions, TrendDirection.BEARISH)
    assert result.path == TrendPath.PULLBACK_CONTINUATION
    assert result.reason == "SCALP_H1_M15_PRIMARY_HIERARCHY"


def test_scalp_h1_m15_primary_path_still_blocks_opposite_m5(monkeypatch):
    monkeypatch.setenv("SCALP_H1_M15_PRIMARY_TREND_ENABLED", "true")
    directions = {
        Timeframe.M5: TrendDirection.BULLISH,
        Timeframe.M15: TrendDirection.BEARISH,
        Timeframe.H1: TrendDirection.BEARISH,
        Timeframe.H4: TrendDirection.NEUTRAL,
        Timeframe.DAILY: TrendDirection.BULLISH,
        Timeframe.WEEKLY: TrendDirection.BULLISH,
    }
    result = assess_trend_path_directions(directions, TrendDirection.BEARISH)
    assert result.reason != "SCALP_H1_M15_PRIMARY_HIERARCHY"
