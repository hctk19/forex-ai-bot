from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from market_analyst.app import _ai_block_code
from market_analyst.data_integrity import assess_price_family_coherence
from market_analyst.market_data import (
    CandleSeries, MarketDataUnavailable, MultiTimeframeData,
)
from market_analyst.models import (
    Candle, TradeAIReview, TradeAIVerdict, Timeframe,
)
from market_analyst.runner import build_provider_snapshot
from market_analyst.signal_safety import assess_signal_safety
from market_analyst.trade_ai import build_trade_review_prompt, trade_review_schema

from test_strict_safety_ig_outcomes import _analysis


NOW = datetime(2026, 8, 26, 1, 30, tzinfo=UTC)


def _codes(values):
    return {item.split(":", 1)[0] for item in values}


def _series(symbol: str, timeframe: Timeframe, price: float, provider: str):
    candle = Candle(NOW - timedelta(hours=1), price, price * 1.01, price * .99, price)
    return CandleSeries(symbol, timeframe, (candle,), provider, NOW)


def _review(**changes):
    review = TradeAIReview(
        TradeAIVerdict.APPROVE, 72, "Özet", "Kanıtlar destekliyor.",
        "Teknik", "Yapı", "Seviyeler", "Haber/makro", "Risk", (),
        True, True, "gpt-5", NOW,
        timing="ENTER_NOW", evidence_balance="SUPPORTS",
        data_quality_acceptable=True, event_risk_acceptable=True,
        correlation_consistent=True, session_execution_acceptable=True,
        holistic_assessment="Bütün bağlam birlikte değerlendirildi.",
    )
    return replace(review, **changes)


def test_contextual_safety_flags_reach_required_ai_but_hard_math_does_not():
    contextual = assess_signal_safety(_analysis(confidence=61, bb=.97))
    assert contextual.passed
    assert contextual.requires_ai_review
    assert not contextual.hard_blockers
    assert {"LOW_CONFIDENCE", "CHASE_BOLLINGER"} <= _codes(contextual.soft_flags)

    tight_stop = assess_signal_safety(_analysis(stop_atr=.80))
    assert not tight_stop.passed
    assert "STOP_TOO_TIGHT" in _codes(tight_stop.hard_blockers)

    below_floor = assess_signal_safety(_analysis(confidence=54))
    assert not below_floor.passed
    assert "CONFIDENCE_HARD_FLOOR" in _codes(below_floor.hard_blockers)


def test_holistic_ai_approval_contract_is_fail_closed(monkeypatch):
    monkeypatch.setenv("AI_TRADE_REVIEW_MIN_CONFIDENCE", "60")
    assert _ai_block_code(_review(), required=True) is None
    assert _ai_block_code(_review(confidence=59), required=True) == "AI_REJECTED"
    assert _ai_block_code(_review(timing="WAIT_RETEST"), required=True) == "AI_REJECTED"
    assert _ai_block_code(
        _review(data_quality_acceptable=False), required=True,
    ) == "AI_REJECTED"
    assert _ai_block_code(
        _review(evidence_balance="MIXED", confidence=69), required=True,
    ) == "AI_REJECTED"
    assert _ai_block_code(
        _review(evidence_balance="MIXED", confidence=75), required=True,
    ) is None


def test_trade_ai_schema_and_prompt_require_nontechnical_context():
    properties = trade_review_schema()["properties"]
    assert {
        "timing", "evidence_balance", "data_quality_acceptable",
        "event_risk_acceptable", "correlation_consistent",
        "session_execution_acceptable", "holistic_assessment",
    } <= set(properties)
    prompt = build_trade_review_prompt({"symbol": "XAU/USD", "decision": "BUY"})
    for concept in ("veri", "korelasyon", "ekonomik takvim", "fiyatlan"):
        assert concept in prompt.casefold()
    assert "bid/ask veya spread bulunmaması tek başına" in prompt
    assert "zorunlu deterministik ig kapısında" in prompt.casefold()


def test_price_family_integrity_blocks_wti_point_currency_mixture():
    mixed = MultiTimeframeData("WTI", {
        Timeframe.M5: _series("WTI", Timeframe.M5, 8074.0, "ig"),
        Timeframe.H1: _series("WTI", Timeframe.H1, 84.0, "yfinance"),
    }, NOW)
    result = assess_price_family_coherence(mixed)
    assert not result.passed
    assert result.max_ratio is not None and result.max_ratio > 90
    assert "PRICE_FAMILY_SCALE_MISMATCH" in _codes(result.blockers)

    coherent = MultiTimeframeData("WTI", {
        Timeframe.M5: _series("WTI", Timeframe.M5, 84.1, "ig"),
        Timeframe.H1: _series("WTI", Timeframe.H1, 83.9, "yfinance"),
    }, NOW)
    assert assess_price_family_coherence(coherent).passed


def test_provider_snapshot_normalizes_allowlisted_ig_scale_before_analysis():
    class Provider:
        @staticmethod
        def is_commodity_symbol(symbol):
            return symbol == "WTI"

        @staticmethod
        def effective_provider_name(_symbol, timeframe):
            return "ig" if timeframe == Timeframe.M5 else "yfinance"

        @staticmethod
        def get_completed_candles(_symbol, timeframe, _limit, **_kwargs):
            price = 8074.0 if timeframe == Timeframe.M5 else 84.0
            return (Candle(NOW - timedelta(hours=1), price, price * 1.01, price * .99, price),)

    snapshot = build_provider_snapshot(
        "WTI", Provider(), limit=1,
        timeframes=(Timeframe.M5, Timeframe.H1),
    )
    assert snapshot.get(Timeframe.M5).latest.close == pytest.approx(80.74)
    assert snapshot.get(Timeframe.H1).latest.close == pytest.approx(84.0)


def test_provider_snapshot_still_fails_on_ambiguous_noncontract_scale():
    class Provider:
        @staticmethod
        def is_commodity_symbol(symbol):
            return symbol == "WTI"

        @staticmethod
        def effective_provider_name(_symbol, timeframe):
            return "ig" if timeframe == Timeframe.M5 else "yfinance"

        @staticmethod
        def get_completed_candles(_symbol, timeframe, _limit, **_kwargs):
            price = 430.0 if timeframe == Timeframe.M5 else 84.0
            return (Candle(NOW - timedelta(hours=1), price, price * 1.01, price * .99, price),)

    with pytest.raises(MarketDataUnavailable, match="PRICE_FAMILY_NORMALIZATION_BLOCK"):
        build_provider_snapshot(
            "WTI", Provider(), limit=1,
            timeframes=(Timeframe.M5, Timeframe.H1),
        )
