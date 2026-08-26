"""Safety regressions for delayed IG commodity PRICE subscriptions."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.reporting import render_telegram_analysis
from market_analyst.signal_safety import assess_live_execution

from test_strict_safety_ig_outcomes import _analysis, _codes


NOW = datetime(2026, 8, 26, 12, 38, tzinfo=UTC)


def _snapshot(
    symbol: str = "XAU/USD", *, close: float = 2500.0,
    age_after_close_seconds: int = 300, provider: str = "ig",
    now: datetime = NOW,
) -> MultiTimeframeData:
    completed_at = now - timedelta(seconds=age_after_close_seconds)
    candle_open = completed_at - timedelta(minutes=5)
    candle = Candle(candle_open, close - 1, close + 2, close - 2, close)
    series = CandleSeries(symbol, Timeframe.M5, (candle,), provider, now)
    return MultiTimeframeData(symbol, {Timeframe.M5: series}, now)


def _delayed_quality(reference: float = 2500.0) -> ExecutionQuality:
    return ExecutionQuality(
        90, True, True, (), reference, "IG gecikmeli bid/ask", reference - .2,
        reference + .2, 1.6, "IG", .4, NOW - timedelta(seconds=2), None,
        True, True, "TRADEABLE",
    )


def _router(quality: ExecutionQuality) -> HybridMarketDataProvider:
    router = object.__new__(HybridMarketDataProvider)
    router.ig = SimpleNamespace(
        execution_quality=lambda _snapshot, allow_http=True: quality,
    )
    router._commodity_reference = {}
    return router


def test_delayed_commodity_quote_becomes_honest_closed_m5_reference(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_COMMODITY_M5_FALLBACK_ENABLED", "true")
    runtime_now = datetime.now(UTC)
    snapshot = _snapshot(now=runtime_now)
    quality = _router(_delayed_quality()).final_execution_quality(snapshot)

    assert quality.provider == "ig_closed_m5"
    assert quality.proxy_type == "closed_m5_manual_verification"
    assert quality.reference_price == 2500.0
    assert quality.quote_timestamp == runtime_now - timedelta(minutes=5)
    assert quality.bid is None and quality.ask is None and quality.spread is None
    assert quality.spread_is_acceptable is None
    assert quality.delayed_price is True


def test_fallback_is_limited_to_fresh_ig_m5_and_five_commodities(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_COMMODITY_M5_FALLBACK_ENABLED", "true")
    router = _router(_delayed_quality())

    assert router._delayed_commodity_m5_execution(
        _snapshot(provider="yfinance"), _delayed_quality(), now=NOW,
    ) is None
    assert router._delayed_commodity_m5_execution(
        _snapshot("EUR/USD"), _delayed_quality(), now=NOW,
    ) is None
    assert router._delayed_commodity_m5_execution(
        _snapshot(age_after_close_seconds=901), _delayed_quality(), now=NOW,
    ) is None


def test_fallback_can_be_disabled_without_weakening_delayed_quote_gate(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_COMMODITY_M5_FALLBACK_ENABLED", "false")
    quality = _router(_delayed_quality()).final_execution_quality(_snapshot())
    assert quality.proxy_type is None
    assert "IG_DELAYED_PRICE" in _codes(assess_live_execution(
        _analysis(
            symbol="XAU/USD", entry_low=2499, entry_high=2501,
            stop=2490, target=2520,
        ),
        quality,
        now=NOW,
    ))


def test_manual_m5_reference_passes_levels_but_never_claims_live_or_spread(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_COMMODITY_M5_FALLBACK_ENABLED", "true")
    analysis = _analysis(
        symbol="XAU/USD", entry_low=2499, entry_high=2501,
        stop=2490, target=2520,
    )
    quality = _router(_delayed_quality())._delayed_commodity_m5_execution(
        _snapshot(), _delayed_quality(), now=NOW,
    )
    assert quality is not None
    assessment = assess_live_execution(analysis, quality, now=NOW)

    assert assessment.passed
    assert assessment.fill_price == 2500.0
    assert assessment.actual_rr == 2.0
    assert assessment.spread_to_stop is None
    assert assessment.details["execution_mode"] == "IG_CLOSED_M5_MANUAL_VERIFY"
    assert assessment.details["manual_price_verification_required"] is True
    assert assessment.details["live_price_verified"] is False
    assert assessment.details["spread_verified"] is False


def test_manual_m5_reference_still_obeys_entry_rr_age_and_scope(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_COMMODITY_M5_FALLBACK_ENABLED", "true")
    base = ExecutionQuality(
        70, None, True, (), 2500, "IG tamamlanmış M5 kapanışı",
        provider="ig_closed_m5", quote_timestamp=NOW - timedelta(minutes=5),
        proxy_type="closed_m5_manual_verification", market_open=True,
        delayed_price=True, dealing_flag="TRADEABLE",
    )
    analysis = _analysis(
        symbol="XAU/USD", entry_low=2499, entry_high=2501,
        stop=2490, target=2520,
    )

    assert "ENTRY_ZONE_MISSED" in _codes(assess_live_execution(
        analysis, replace(base, reference_price=2502), now=NOW,
    ))
    low_rr_analysis = _analysis(
        symbol="XAU/USD", entry_low=2499, entry_high=2501,
        stop=2490, target=2505,
    )
    assert "LIVE_RR_TOO_LOW" in _codes(assess_live_execution(
        low_rr_analysis, replace(base, quote_timestamp=NOW), now=NOW,
    ))
    assert "IG_QUOTE_STALE" in _codes(assess_live_execution(
        analysis, replace(base, quote_timestamp=NOW - timedelta(seconds=901)), now=NOW,
    ))
    assert "IG_M5_FALLBACK_SCOPE" in _codes(assess_live_execution(
        _analysis(), replace(base, reference_price=1.1), now=NOW,
    ))


def test_telegram_calls_m5_reference_delayed_and_requires_manual_check(monkeypatch):
    monkeypatch.setenv("IG_DELAYED_COMMODITY_M5_FALLBACK_ENABLED", "true")
    analysis = _analysis(
        symbol="XAU/USD", entry_low=2499, entry_high=2501,
        stop=2490, target=2520,
    )
    quality = _router(_delayed_quality())._delayed_commodity_m5_execution(
        _snapshot(), _delayed_quality(), now=NOW,
    )
    assessment = assess_live_execution(analysis, quality, now=NOW)
    context = dict(analysis.review_context)
    context["live_execution"] = dict(assessment.details)
    message = render_telegram_analysis(replace(analysis, review_context=context))

    assert "IG CANLI FİYATI GECİKMELİ" in message
    assert "IG tamamlanmış M5 kapanışı" in message
    assert "güncel fiyatın giriş bandında olduğunu ve spreadi mutlaka doğrula" in message
    assert "IG anlık:" not in message
    assert "IG canlı işlem fiyatı" not in message
