from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from market_analyst.data_integrity import (
    assess_price_family_coherence,
    normalize_commodity_price_family,
)
from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import HybridMarketDataProvider


NOW = datetime(2026, 8, 26, 2, 0, tzinfo=UTC)


def _series(
    symbol: str,
    timeframe: Timeframe,
    price: float,
    provider: str,
) -> CandleSeries:
    candles = (
        Candle(
            NOW - timedelta(hours=2),
            price * 0.99, price * 1.01, price * 0.98, price * 0.995, 25.0,
        ),
        Candle(
            NOW - timedelta(hours=1),
            price * 0.995, price * 1.02, price * 0.99, price, 30.0,
        ),
    )
    return CandleSeries(symbol, timeframe, candles, provider, NOW)


@pytest.mark.parametrize(
    ("symbol", "ig_price", "anchor", "expected_scale"),
    (
        ("XAU/USD", 2525.0, 2500.0, 1.0),
        ("XAG/USD", 3210.0, 32.0, 0.01),
        ("WTI", 8074.0, 84.0, 0.01),
        ("BRENT", 6810.0, 68.0, 0.01),
        ("NATGAS", 2774.0, 2.70, 0.001),
    ),
)
def test_all_five_commodities_end_in_one_analytical_price_family(
    symbol, ig_price, anchor, expected_scale,
):
    series = {
        Timeframe.M5: _series(symbol, Timeframe.M5, ig_price, "ig"),
        Timeframe.M15: _series(symbol, Timeframe.M15, ig_price * 0.999, "ig"),
        Timeframe.H1: _series(symbol, Timeframe.H1, anchor, "yfinance"),
        Timeframe.H4: _series(symbol, Timeframe.H4, anchor * 1.01, "yfinance"),
        Timeframe.DAILY: _series(symbol, Timeframe.DAILY, anchor * 0.99, "yfinance"),
        Timeframe.WEEKLY: _series(symbol, Timeframe.WEEKLY, anchor * 1.02, "yfinance"),
    }
    result = normalize_commodity_price_family(
        MultiTimeframeData(symbol, series, NOW),
    )

    assert result.passed
    assert result.scales[Timeframe.M5.value] == expected_scale
    assert result.scales[Timeframe.M15.value] == expected_scale
    assert result.applied is (expected_scale != 1.0)
    assert assess_price_family_coherence(result.data).passed
    assert result.data.get(Timeframe.M5).latest.close == pytest.approx(
        ig_price * expected_scale,
    )


def test_scale_conversion_rewrites_complete_ohlc_but_not_volume_or_timestamp():
    raw = _series("BRENT", Timeframe.M5, 6810.0, "ig")
    data = MultiTimeframeData("BRENT", {
        Timeframe.M5: raw,
        Timeframe.H1: _series("BRENT", Timeframe.H1, 68.0, "yfinance"),
    }, NOW)

    result = normalize_commodity_price_family(data)
    converted = result.data.get(Timeframe.M5).candles

    assert result.applied
    assert converted[0].timestamp == raw.candles[0].timestamp
    assert converted[0].volume == raw.candles[0].volume
    assert converted[0].open == pytest.approx(raw.candles[0].open * 0.01)
    assert converted[0].high == pytest.approx(raw.candles[0].high * 0.01)
    assert converted[0].low == pytest.approx(raw.candles[0].low * 0.01)
    assert converted[0].close == pytest.approx(raw.candles[0].close * 0.01)


def test_each_ig_timeframe_is_scaled_independently_when_rest_is_already_decimal():
    data = MultiTimeframeData("WTI", {
        Timeframe.M5: _series("WTI", Timeframe.M5, 8074.0, "ig"),
        Timeframe.M15: _series("WTI", Timeframe.M15, 8050.0, "ig"),
        Timeframe.H1: _series("WTI", Timeframe.H1, 84.0, "yfinance"),
        Timeframe.DAILY: _series("WTI", Timeframe.DAILY, 82.0, "yfinance"),
        Timeframe.WEEKLY: _series("WTI", Timeframe.WEEKLY, 83.0, "ig"),
    }, NOW)

    result = normalize_commodity_price_family(data)

    assert result.passed
    assert result.scales == {
        "5m": 0.01, "15m": 0.01, "1h": 1.0,
        "1d": 1.0, "1w": 1.0,
    }
    assert result.data.get(Timeframe.WEEKLY).latest.close == pytest.approx(83.0)


def test_ambiguous_scale_is_not_rewritten_and_remains_blocked():
    data = MultiTimeframeData("WTI", {
        Timeframe.M5: _series("WTI", Timeframe.M5, 430.0, "ig"),
        Timeframe.H1: _series("WTI", Timeframe.H1, 84.0, "yfinance"),
    }, NOW)

    result = normalize_commodity_price_family(data)

    assert not result.passed
    assert not result.applied
    assert result.data is data
    assert result.blockers[0].startswith("PRICE_SCALE_UNRESOLVED:5m")


def test_xau_coherent_price_family_is_never_rescaled():
    data = MultiTimeframeData("XAU/USD", {
        Timeframe.M5: _series("XAU/USD", Timeframe.M5, 2525.0, "ig"),
        Timeframe.H1: _series("XAU/USD", Timeframe.H1, 2500.0, "yfinance"),
    }, NOW)

    result = normalize_commodity_price_family(data)

    assert result.passed
    assert not result.applied
    assert result.data is data
    assert result.scales == {"5m": 1.0, "1h": 1.0}


@pytest.mark.parametrize(
    ("symbol", "raw_quote", "candle_price", "expected_scale"),
    (
        ("XAU/USD", 2525.0, 2525.0, 1.0),
        ("XAG/USD", 3210.0, 32.10, 0.01),
        ("WTI", 8074.0, 80.74, 0.01),
        ("BRENT", 6810.0, 68.10, 0.01),
        ("NATGAS", 2774.0, 2.774, 0.001),
    ),
)
def test_live_ig_bid_ask_uses_same_verified_scale_as_analytical_snapshot(
    symbol, raw_quote, candle_price, expected_scale,
):
    snapshot = MultiTimeframeData(symbol, {
        Timeframe.M5: _series(symbol, Timeframe.M5, candle_price, "ig"),
    }, NOW)
    quality = ExecutionQuality(
        score=100,
        spread_is_acceptable=True,
        data_is_fresh=True,
        reference_price=raw_quote,
        reference_price_source="IG streaming canlı bid/ask orta fiyatı",
        bid=raw_quote * 0.9999,
        ask=raw_quote * 1.0001,
        spread_bps=2.0,
        provider="ig_stream",
        spread=raw_quote * 0.0002,
        quote_timestamp=NOW,
        market_open=True,
        delayed_price=False,
        dealing_flag="DEAL",
    )
    router = object.__new__(HybridMarketDataProvider)

    normalized = router._normalize_commodity_execution_quality(snapshot, quality)

    assert normalized.reference_price == pytest.approx(raw_quote * expected_scale)
    assert normalized.bid == pytest.approx(quality.bid * expected_scale)
    assert normalized.ask == pytest.approx(quality.ask * expected_scale)
    assert normalized.spread == pytest.approx(quality.spread * expected_scale)


def test_ambiguous_live_ig_scale_removes_fill_prices_fail_closed():
    snapshot = MultiTimeframeData("WTI", {
        Timeframe.M5: _series("WTI", Timeframe.M5, 84.0, "ig"),
    }, NOW)
    quality = ExecutionQuality(
        100, True, True,
        reference_price=430.0,
        reference_price_source="IG streaming canlı bid/ask orta fiyatı",
        bid=429.0,
        ask=431.0,
        provider="ig_stream",
        spread=2.0,
        quote_timestamp=NOW,
        market_open=True,
        delayed_price=False,
        dealing_flag="DEAL",
    )
    router = object.__new__(HybridMarketDataProvider)

    rejected = router._normalize_commodity_execution_quality(snapshot, quality)

    assert rejected.reference_price is None
    assert rejected.bid is None
    assert rejected.ask is None
    assert rejected.spread_is_acceptable is False
