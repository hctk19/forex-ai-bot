"""Regressions for the commodity IG/Yahoo route and quote-unit safety."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import CandleSeries, MarketDataUnavailable, MultiTimeframeData
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import COMMODITY_STATUS_ORDER, HybridMarketDataProvider
from market_analyst.yfinance_provider import YFinanceProvider


MONDAY = datetime(2026, 8, 24, 19, 41, tzinfo=UTC)
FRIDAY_D1 = datetime(2026, 8, 21, 0, 0, tzinfo=UTC)


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return MONDAY.astimezone(tz) if tz else MONDAY.replace(tzinfo=None)


def _daily_history(count=260, *, base=100.0):
    return tuple(
        Candle(
            FRIDAY_D1 - timedelta(days=count - index - 1),
            base + index * 0.01,
            base + index * 0.01 + 0.2,
            base + index * 0.01 - 0.2,
            base + index * 0.01 + 0.05,
        )
        for index in range(count)
    )


class _ForbiddenTwelveData:
    def __init__(self):
        self.calls = []

    def get_completed_candles(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("Commodity TwelveData route must remain disabled")


class _IGValues:
    configured = False
    authenticated = False
    candle_store = None

    def __init__(self, values):
        self.values = values
        self.calls = []

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        values = self.values.get((symbol, timeframe))
        if values is None:
            raise MarketDataUnavailable("IG_UNAVAILABLE")
        return values[-limit:]


class _YahooValues:
    def __init__(self, values):
        self.values = values
        self.calls = []

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        values = self.values.get((symbol, timeframe))
        if values is None:
            raise MarketDataUnavailable("YFINANCE_UNAVAILABLE")
        return values[-limit:]


def test_all_five_commodities_skip_twelvedata_when_disabled():
    history = _daily_history()
    td = _ForbiddenTwelveData()
    ig = _IGValues({(symbol, Timeframe.DAILY): history for symbol in COMMODITY_STATUS_ORDER})
    yahoo = _YahooValues({})
    with patch.dict(os.environ, {"COMMODITY_TWELVEDATA_ENABLED": "false"}), patch(
        "market_analyst.provider_router._market_data.datetime", _FrozenDateTime,
    ):
        router = HybridMarketDataProvider(td, yahoo, ig)
        for symbol in COMMODITY_STATUS_ORDER:
            assert len(router.get_completed_candles(symbol, Timeframe.DAILY, 260)) == 260

    assert td.calls == []
    assert yahoo.calls == []
    assert {call[0] for call in ig.calls} == set(COMMODITY_STATUS_ORDER)


def test_friday_daily_candle_is_valid_after_monday_reopen():
    with patch.dict(os.environ, {"COMMODITY_TWELVEDATA_ENABLED": "false"}):
        router = HybridMarketDataProvider(
            _ForbiddenTwelveData(), _YahooValues({}), _IGValues({}),
        )
    usable, reason, expected = router._commodity_freshness(
        "BRENT", Timeframe.DAILY, FRIDAY_D1, None, MONDAY,
    )
    assert usable is True
    assert reason == "EXPECTED_COMPLETED_CANDLE_PRESENT"
    assert expected == FRIDAY_D1


def test_xag_insufficient_ig_daily_depth_falls_back_to_session_valid_yahoo():
    td = _ForbiddenTwelveData()
    ig = _IGValues({("XAG/USD", Timeframe.DAILY): _daily_history(55)})
    yahoo_history = _daily_history(260, base=35.0)
    yahoo = _YahooValues({("XAG/USD", Timeframe.DAILY): yahoo_history})
    with patch.dict(os.environ, {"COMMODITY_TWELVEDATA_ENABLED": "false"}), patch(
        "market_analyst.provider_router._market_data.datetime", _FrozenDateTime,
    ):
        router = HybridMarketDataProvider(td, yahoo, ig)
        selected = router.get_completed_candles("XAG/USD", Timeframe.DAILY, 260)

    assert selected == yahoo_history
    assert td.calls == []
    assert len(ig.calls) == 1
    assert len(yahoo.calls) == 1
    assert router.effective_provider_name("XAG/USD", Timeframe.DAILY) == "yfinance"


def test_natgas_ig_integer_quote_is_normalized_to_analytical_price_family():
    candle = Candle(
        MONDAY - timedelta(minutes=10), 2.770, 2.780, 2.760, 2.774,
    )
    series = CandleSeries("NATGAS", Timeframe.M5, (candle,), "ig", MONDAY)
    snapshot = MultiTimeframeData("NATGAS", {Timeframe.M5: series}, MONDAY)
    quality = ExecutionQuality(
        100, True, True, (), 2774.0, "IG streaming canlı bid/ask orta fiyatı",
        2773.0, 2775.0, 7.21, "ig_stream", 2.0, MONDAY, None, True,
    )
    with patch.dict(os.environ, {"COMMODITY_TWELVEDATA_ENABLED": "false"}):
        router = HybridMarketDataProvider(
            _ForbiddenTwelveData(), _YahooValues({}), _IGValues({}),
        )
        normalized = router._normalize_commodity_execution_quality(snapshot, quality)

    assert normalized.reference_price == pytest.approx(2.774)
    assert normalized.bid == pytest.approx(2.773)
    assert normalized.ask == pytest.approx(2.775)
    assert normalized.spread == pytest.approx(0.002)
    assert normalized.spread_bps == quality.spread_bps
    assert "ölçek normalize edildi" in normalized.reference_price_source
