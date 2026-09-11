from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from market_analyst.ig_provider import IGUnavailable
from market_analyst.models import SetupQuality, TradeAIReview, TradeAIVerdict
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.signal_safety import assess_live_execution

from test_index_stream_market_truth_delayed_m5 import _snapshot
from test_strict_safety_ig_outcomes import _analysis, _codes


NOW = datetime(2026, 9, 11, 7, 27, 46, tzinfo=UTC)


def _review(confidence: int = 82):
    return TradeAIReview(
        TradeAIVerdict.APPROVE, confidence, "Onay", "Kanıtlar uyumlu.",
        "Teknik uygun.", "Yapı uygun.", "Seviyeler uygun.",
        "Makro uygun.", "Risk uygun.", (), True, True,
        "gpt-5.6-luna", NOW, available=True,
    )


def _router(*, age_seconds: float = 0.2, allowed: bool = True):
    ref = {
        "mid": 100.0,
        "bid": 99.8,
        "offer": 100.2,
        "timestamp": NOW - timedelta(seconds=age_seconds),
        "age_seconds": age_seconds,
        "dealing_flag": "DEAL" if allowed else "CLOSED",
        "delayed_price": True,
        "new_entry_allowed": allowed,
    }
    stream = SimpleNamespace(
        delayed_manual_reference=lambda _symbol, now=None: ref if allowed else None,
    )
    def fail(_snapshot, allow_http=True):
        raise IGUnavailable("temporary", category="IG_UNKNOWN_ERROR")
    router = object.__new__(HybridMarketDataProvider)
    router.ig = SimpleNamespace(stream=stream, execution_quality=fail)
    router._commodity_reference = {}
    return router


def _strong_nas100(*, ai_confidence: int = 82, setup_confidence: int = 59):
    analysis = _analysis(
        symbol="NAS100", confidence=setup_confidence,
        entry_low=99.0, entry_high=101.0, stop=95.0, target=110.0,
    )
    context = dict(analysis.review_context)
    context.update({
        "trend_path": "STRICT",
        "confirmation_tier": "STRONG_CONFIRMATION",
    })
    return replace(
        analysis,
        setup_quality=SetupQuality.A_PLUS,
        review_context=context,
        ai_review=_review(ai_confidence),
    )


def test_rest_error_uses_fresh_delayed_ig_stream_as_manual_only_reference(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_INDEX_STREAM_FALLBACK_ENABLED", "true")
    quality = _router().final_execution_quality(_snapshot())

    assert quality.provider == "ig_stream_delayed_manual"
    assert quality.proxy_type == "ig_delayed_stream_manual_verification"
    assert quality.reference_price == 100.0
    assert quality.delayed_price is True
    assert quality.market_open is True
    assert quality.spread_is_acceptable is None


def test_delayed_stream_manual_path_passes_only_strong_ai_approved_index(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_INDEX_STREAM_FALLBACK_ENABLED", "true")
    monkeypatch.setenv("IG_DELAYED_INDEX_STREAM_MIN_AI_CONFIDENCE", "75")
    monkeypatch.setenv("IG_DELAYED_INDEX_STREAM_MIN_SIGNAL_CONFIDENCE", "52")
    quality = _router().final_execution_quality(_snapshot())

    result = assess_live_execution(_strong_nas100(), quality, now=NOW)
    assert result.passed
    assert result.details["execution_mode"] == "IG_DELAYED_STREAM_MANUAL_VERIFY"
    assert result.details["manual_price_verification_required"] is True
    assert result.details["live_price_verified"] is False
    assert result.details["spread_verified"] is False

    low_ai = assess_live_execution(_strong_nas100(ai_confidence=70), quality, now=NOW)
    assert "IG_DELAYED_STREAM_AI_CONFIDENCE" in _codes(low_ai)

    low_setup = assess_live_execution(_strong_nas100(setup_confidence=49), quality, now=NOW)
    assert "IG_DELAYED_STREAM_SIGNAL_CONFIDENCE" in _codes(low_setup)


def test_rest_error_fallback_fails_closed_when_stream_not_eligible(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_INDEX_STREAM_FALLBACK_ENABLED", "true")
    router = _router(allowed=False)
    try:
        router.final_execution_quality(_snapshot())
    except IGUnavailable:
        pass
    else:
        raise AssertionError("REST error must remain fail-closed without eligible IG stream state")
