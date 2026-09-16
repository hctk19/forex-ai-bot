"""Verified broker tail may supplement a complete Yahoo indicator history."""
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pytest

from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.ig_provider import IGUnavailable
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import HybridMarketDataProvider


def bars(start, n, minutes, price):
    return tuple(Candle(start + timedelta(minutes=minutes * i), price, price + 1, price - 1, price) for i in range(n))


def run_case(last_ig_open, *, symbol="NATGAS"):
    now = datetime(2026, 9, 16, 14, 31, tzinfo=UTC)
    yahoo_start = datetime(2026, 9, 15, 16, 45, tzinfo=UTC)
    if last_ig_open.minute == 20:
        yahoo_start += timedelta(minutes=5)
    yahoo = bars(yahoo_start, 260, 5, 2.938)
    ig = bars(last_ig_open - timedelta(minutes=130), 27, 5, 2938.0)
    with TemporaryDirectory() as directory:
        store = CommodityCandleStore(database_url="", sqlite_path=f"{directory}/candles.sqlite3")
        store.upsert(symbol, Timeframe.M5, ig, source="IG_STREAM")
        td, yf, broker = Mock(), Mock(), Mock(configured=True)
        yf.get_completed_candles.return_value = yahoo
        yf.cached_candles.return_value = yahoo
        broker.candle_store = store
        broker._markets = {}
        broker.stream.dealing_status.return_value = {
            "price_connected": True, "new_entry_allowed": True,
            "dealing_flag": "DEAL", "delayed_price": True,
        }
        broker.get_completed_candles.side_effect = IGUnavailable("historical allowance")
        router = HybridMarketDataProvider(td, yf, broker)
        router.commodity_twelvedata_enabled = False
        clock = Mock(wraps=datetime)
        clock.now.return_value = now
        with patch("market_analyst.provider_router._market_data.datetime", clock):
            selected = router.get_completed_candles(symbol, Timeframe.M5, 260)
        return router.effective_provider_name(symbol, Timeframe.M5), selected, yahoo


def test_27_broker_m5_candles_stitch_with_yahoo_only_if_current():
    provider, selected, yahoo = run_case(datetime(2026, 9, 16, 14, 25, tzinfo=UTC))
    assert provider == "ig"
    assert len(selected) == 260
    assert selected[-1].timestamp == datetime(2026, 9, 16, 14, 25, tzinfo=UTC)
    assert selected[-1].close == pytest.approx(2.938)
    assert selected[0].timestamp == yahoo[0].timestamp + timedelta(minutes=5)


def test_missing_expected_ig_m5_keeps_verified_yahoo_without_false_freshness():
    provider, selected, yahoo = run_case(datetime(2026, 9, 16, 14, 20, tzinfo=UTC))
    assert provider == "yfinance"
    assert selected == yahoo
