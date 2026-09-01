"""Regressions for FX candidates when IG final REST quote is unavailable."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.reporting import render_telegram_analysis
from market_analyst.signal_safety import assess_live_execution

from test_strict_safety_ig_outcomes import _analysis, _codes


NOW = datetime(2026, 9, 1, 1, 9, tzinfo=UTC)


def _snapshot(symbol: str = "EUR/JPY", close: float = 185.62):
    candle = Candle(
        NOW - timedelta(minutes=9), close - .02, close + .03, close - .03, close,
    )
    series = CandleSeries(symbol, Timeframe.M5, (candle,), "yfinance", NOW)
    return MultiTimeframeData(symbol, {Timeframe.M5: series}, NOW)


def test_fx_closed_m5_fallback_is_fresh_manual_reference(monkeypatch):
    monkeypatch.setenv("FX_MANUAL_M5_FALLBACK_ENABLED", "true")
    router = object.__new__(HybridMarketDataProvider)

    quality = router._fx_closed_m5_execution(_snapshot(), now=NOW)

    assert quality is not None
    assert quality.provider == "yfinance_closed_m5"
    assert quality.proxy_type == "fx_closed_m5_manual_verification"
    assert quality.reference_price == 185.62
    assert quality.quote_timestamp == NOW - timedelta(minutes=4)
    assert quality.market_open is True
    assert quality.spread_is_acceptable is None


def test_fx_manual_reference_keeps_entry_and_rr_checks(monkeypatch):
    monkeypatch.setenv("FX_MANUAL_M5_FALLBACK_ENABLED", "true")
    analysis = _analysis(
        "EUR/JPY", entry_low=185.61, entry_high=185.63,
        stop=185.54, target=185.77, stop_atr=1.3,
    )
    quality = ExecutionQuality(
        70, None, True, (), 185.62,
        "M5 kapanmış FX referansı (manuel doğrulama gerekli)",
        provider="yfinance_closed_m5",
        quote_timestamp=NOW - timedelta(minutes=4),
        proxy_type="fx_closed_m5_manual_verification",
        market_open=True,
    )

    result = assess_live_execution(analysis, quality, now=NOW)

    assert result.passed
    assert result.actual_rr is not None and result.actual_rr >= 1.5
    assert result.details["execution_mode"] == "FX_CLOSED_M5_MANUAL_VERIFY"
    assert result.details["manual_price_verification_required"] is True
    assert result.details["spread_verified"] is False

    missed = assess_live_execution(
        analysis,
        ExecutionQuality(
            70, None, True, (), 185.70, "manual",
            provider="yfinance_closed_m5",
            quote_timestamp=NOW - timedelta(minutes=4),
            proxy_type="fx_closed_m5_manual_verification",
            market_open=True,
        ),
        now=NOW,
    )
    assert "ENTRY_ZONE_MISSED" in _codes(missed)


def test_fx_manual_reference_never_applies_to_non_fx(monkeypatch):
    monkeypatch.setenv("FX_MANUAL_M5_FALLBACK_ENABLED", "true")
    analysis = _analysis("XAU/USD")
    quality = ExecutionQuality(
        70, None, True, (), 1.1, "manual",
        provider="yfinance_closed_m5",
        quote_timestamp=NOW - timedelta(minutes=4),
        proxy_type="fx_closed_m5_manual_verification",
        market_open=True,
    )

    assert "FX_M5_FALLBACK_SCOPE" in _codes(
        assess_live_execution(analysis, quality, now=NOW)
    )


def test_fx_manual_telegram_says_quote_unavailable_not_delayed(monkeypatch):
    monkeypatch.setenv("FX_MANUAL_M5_FALLBACK_ENABLED", "true")
    analysis = _analysis(
        "EUR/JPY", entry_low=185.61, entry_high=185.63,
        stop=185.54, target=185.77, stop_atr=1.3,
    )
    quality = ExecutionQuality(
        70, None, True, (), 185.62, "manual",
        provider="yfinance_closed_m5",
        quote_timestamp=NOW - timedelta(minutes=4),
        proxy_type="fx_closed_m5_manual_verification",
        market_open=True,
    )
    assessment = assess_live_execution(analysis, quality, now=NOW)
    context = dict(analysis.review_context)
    context["live_execution"] = dict(assessment.details)

    message = render_telegram_analysis(replace(analysis, review_context=context))

    assert "IG CANLI KOTASYONU ALINAMADI" in message
    assert "IG CANLI FİYATI GECİKMELİ" not in message
    assert "FX tamamlanmış M5 kapanışı" in message
