from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.models import Candle, Timeframe, TradeAIReview, TradeAIVerdict
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.runner import analysis_history_limit
from market_analyst.signal_safety import assess_live_execution

from test_strict_safety_ig_outcomes import _analysis, _codes


NOW = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)


def _status(*, allowed=True, delayed=True):
    return {
        "price_connected": True,
        "dealing_flag": "DEAL" if allowed else "CLOSED",
        "new_entry_allowed": allowed,
        "market_active": allowed,
        "delayed_price": delayed,
    }


def _snapshot(close=100.0, age_after_close_seconds=300):
    completed_at = NOW - timedelta(seconds=age_after_close_seconds)
    candle = Candle(
        completed_at - timedelta(minutes=5), close - 1, close + 1,
        close - 2, close,
    )
    return MultiTimeframeData(
        "NAS100",
        {Timeframe.M5: CandleSeries(
            "NAS100", Timeframe.M5, (candle,), "ig_persistent", NOW,
        )},
        NOW,
    )


def _router(status):
    router = object.__new__(HybridMarketDataProvider)
    router.ig = SimpleNamespace(
        stream=SimpleNamespace(dealing_status=lambda _symbol: status),
    )
    router._commodity_reference = {}
    return router


def _approved_review():
    return TradeAIReview(
        TradeAIVerdict.APPROVE, 75, "Onay", "Kanıtlar uyumlu.",
        "Teknik uygun.", "Yapı uygun.", "Seviyeler uygun.",
        "Makro uygun.", "Risk uygun.", (), True, True,
        "gpt-5.6-terra", NOW, available=True,
    )


def test_index_stream_contract_keeps_260_history_limit():
    provider = SimpleNamespace(
        analysis_history_limit=lambda symbol, timeframe, default: (
            260 if symbol == "NAS100" and timeframe in {Timeframe.M5, Timeframe.M15}
            else None
        ),
        provider_name=lambda _symbol: "yfinance",
    )
    assert analysis_history_limit(provider, "NAS100", Timeframe.M5) == 260
    assert analysis_history_limit(provider, "NAS100", Timeframe.M15) == 260


def test_ig_dealing_flag_overrides_yahoo_cash_session_only_for_market_truth():
    router = _router(_status())
    yahoo = ExecutionQuality(
        70, None, True, reference_price=100, provider="yfinance",
        market_open=False,
    )
    routed = router._apply_index_stream_market_truth(_snapshot(), yahoo)
    assert routed.market_open is True
    assert routed.dealing_flag == "DEAL"
    assert routed.delayed_price is True
    assert routed.provider == "yfinance"


def test_delayed_index_becomes_manual_completed_m5_not_fake_live(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_INDEX_M5_FALLBACK_ENABLED", "true")
    router = _router(_status())
    delayed = ExecutionQuality(
        80, True, True, reference_price=100, provider="IG",
        market_open=True, delayed_price=True, dealing_flag="DEAL",
    )
    quality = router._delayed_index_m5_execution(
        _snapshot(), delayed, now=NOW,
    )
    assert quality is not None
    assert quality.provider == "ig_index_closed_m5"
    assert quality.proxy_type == "closed_m5_manual_verification"
    assert quality.reference_price == 100
    assert quality.bid is None and quality.ask is None
    assert quality.spread_is_acceptable is None


def test_manual_index_path_requires_strict_strong_a_quality_and_confidence(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_INDEX_M5_FALLBACK_ENABLED", "true")
    router = _router(_status())
    delayed = ExecutionQuality(
        80, True, True, reference_price=100, provider="IG",
        market_open=True, delayed_price=True, dealing_flag="DEAL",
    )
    quality = router._delayed_index_m5_execution(_snapshot(), delayed, now=NOW)
    base = _analysis(
        symbol="NAS100", confidence=72, entry_low=99, entry_high=101,
        stop=90, target=120,
    )
    context = dict(base.review_context)
    context.update({
        "trend_path": "STRICT",
        "confirmation_tier": "STRONG_CONFIRMATION",
    })
    strong = replace(base, review_context=context, ai_review=_approved_review())
    assert assess_live_execution(strong, quality, now=NOW).passed

    assert "IG_DELAYED_INDEX_AI" in _codes(
        assess_live_execution(replace(strong, ai_review=None), quality, now=NOW)
    )

    weak = replace(strong, confidence=69)
    assert "IG_DELAYED_INDEX_CONFIDENCE" in _codes(
        assess_live_execution(weak, quality, now=NOW)
    )
    non_strict_context = dict(context)
    non_strict_context["trend_path"] = "PULLBACK_CONTINUATION"
    non_strict = replace(strong, review_context=non_strict_context)
    assert "IG_DELAYED_INDEX_TREND" in _codes(
        assess_live_execution(non_strict, quality, now=NOW)
    )


def test_closed_or_stale_index_never_gets_manual_fallback(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_INDEX_M5_FALLBACK_ENABLED", "true")
    delayed = ExecutionQuality(
        80, True, True, reference_price=100, provider="IG",
        market_open=True, delayed_price=True, dealing_flag="DEAL",
    )
    assert _router(_status(allowed=False))._delayed_index_m5_execution(
        _snapshot(), delayed, now=NOW,
    ) is None
    assert _router(_status())._delayed_index_m5_execution(
        _snapshot(age_after_close_seconds=901), delayed, now=NOW,
    ) is None
