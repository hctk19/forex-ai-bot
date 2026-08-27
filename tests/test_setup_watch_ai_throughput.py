"""Focused regressions for controlled opposing-zone signal throughput."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory

from market_analyst.memory import AnalysisMemory
from market_analyst.models import (
    ConfidenceBreakdown, Decision, MarketAnalysis, MarketRegime, PriceZone,
    SetupQuality, Timeframe, TradeIdea, TradePlanValidation,
)
from market_analyst.signal_safety import assess_signal_safety


NOW = datetime(2026, 8, 27, 2, 25, tzinfo=UTC)


def _analysis(reference: float, *, confirmed=()) -> MarketAnalysis:
    stop = 185.65198547721613
    target = 185.89056401933942
    setup_atr = 0.07415889583205715
    risk = reference - stop
    context = {
        "trend_alignment_score": 100,
        "trend_dominant_weight": 50,
        "trend_opposing_weight": 0,
        "confirmation_tier": "STRONG_CONFIRMATION",
        "technical_evidence": {
            "adx_slope": 0.8,
            "indicators": (
                {"name": "Bollinger20x2", "value": 0.70, "direction": "neutral"},
                {"name": "RSI14", "value": 58, "direction": "neutral"},
                {"name": "MACD", "value": 0.2, "direction": "bullish"},
            ),
        },
    }
    if confirmed:
        context["confirmed_setup_watches"] = tuple(confirmed)
    return MarketAnalysis(
        "EUR/JPY", NOW, Decision.BUY, 67, MarketRegime.STRONG_TREND,
        ConfidenceBreakdown(80, 50, 50, 70, 90, 70, 85, 75, 50, 70),
        "A+ güçlü teyitli aday",
        zones=(PriceZone(
            "Pivot direnç", 185.7317855834961, 185.77022857666014,
            Timeframe.H1, "resistance", 65, "Üretim logu bölgesi",
        ),),
        trade_idea=TradeIdea(
            reference - 0.0001, reference + 0.0001, stop, (target,),
            "Manuel risk", reference_price=reference,
            reference_price_source="M5 kapanmış mum", setup_atr=setup_atr,
        ),
        setup_quality=SetupQuality.A_PLUS,
        trade_plan_validation=TradePlanValidation(
            True, reference, "M5 kapanmış mum", setup_atr, risk,
            risk / setup_atr, risk / reference * 100, 1.5,
            ((target - reference) / risk,),
        ),
        review_context=context,
    )


def _codes(items) -> set[str]:
    return {str(item).split(":", 1)[0] for item in items}


def test_shallow_opposing_zone_edge_reaches_required_ai_review():
    assessment = assess_signal_safety(_analysis(185.73199462890625))
    assert assessment.passed is True
    assert assessment.requires_ai_review is True
    assert "OPPOSING_ZONE_EDGE_AI_REVIEW" in _codes(assessment.soft_flags)
    assert "OPPOSING_ZONE_ENTRY" not in _codes(assessment.hard_blockers)


def test_deep_opposing_zone_entry_still_fails_closed():
    assessment = assess_signal_safety(_analysis(185.7500))
    assert assessment.passed is False
    assert "OPPOSING_ZONE_ENTRY" in _codes(assessment.hard_blockers)


def test_setup_watch_needs_distinct_closed_candles_before_confirmation():
    with TemporaryDirectory() as directory:
        memory = AnalysisMemory(f"{directory}/state.db")
        zone = {
            "label": "Pivot direnç", "timeframe": "1h", "kind": "resistance",
            "lower": 185.7317, "upper": 185.7702, "reference_price": 185.75,
        }
        memory.upsert_setup_watch(
            symbol="EUR/JPY", direction="BUY", setup_quality="A+",
            confidence=67, invalidation=185.65, zone=zone, now=NOW,
        )
        first_at = NOW + timedelta(minutes=5)
        first = memory.observe_setup_watches(
            "EUR/JPY", candle_at=first_at, high=185.79, low=185.76,
            close=185.78, now=first_at,
        )
        assert first == ()
        duplicate = memory.observe_setup_watches(
            "EUR/JPY", candle_at=first_at, high=185.79, low=185.76,
            close=185.78, now=first_at + timedelta(seconds=10),
        )
        assert duplicate == ()
        second_at = NOW + timedelta(minutes=10)
        confirmed = memory.observe_setup_watches(
            "EUR/JPY", candle_at=second_at, high=185.80, low=185.77,
            close=185.79, now=second_at,
        )
        assert len(confirmed) == 1
        assert confirmed[0]["direction"] == "BUY"
        assert confirmed[0]["outside_closes"] == 2


def test_confirmed_watch_turns_matching_zone_into_ai_review_not_auto_signal():
    confirmed = ({
        "direction": "BUY", "zone_lower": 185.7317,
        "zone_upper": 185.7702, "outside_closes": 2,
    },)
    assessment = assess_signal_safety(_analysis(185.7450, confirmed=confirmed))
    assert assessment.passed is True
    assert assessment.requires_ai_review is True
    assert "CONFIRMED_WATCH_BREAKOUT" in _codes(assessment.soft_flags)


if __name__ == "__main__":
    test_shallow_opposing_zone_edge_reaches_required_ai_review()
    test_deep_opposing_zone_entry_still_fails_closed()
    test_setup_watch_needs_distinct_closed_candles_before_confirmation()
    test_confirmed_watch_turns_matching_zone_into_ai_review_not_auto_signal()
    print("setup-watch regressions: 4/4 passed")
