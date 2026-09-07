from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import pytest

from market_analyst.commodity_store import aggregate_complete_candles
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import HybridMarketDataProvider


def _flat(start, count, seconds, price):
    return tuple(
        Candle(start + timedelta(seconds=seconds*i), price, price+1, price-1, price)
        for i in range(count)
    )


def test_m5_can_aggregate_directly_to_h4_without_fabrication():
    start = datetime(2026, 9, 7, 8, 0, tzinfo=UTC)
    candles = _flat(start, 96, 300, 100.0)
    result = aggregate_complete_candles(
        candles, Timeframe.M5, Timeframe.H4,
        now=datetime(2026, 9, 7, 16, 1, tzinfo=UTC),
    )
    assert len(result) == 2
    assert result[0].timestamp == start
    assert result[1].timestamp == start + timedelta(hours=4)


@pytest.mark.parametrize(
    ("symbol", "ig_price", "yf_price", "expected"),
    [
        ("XAU/USD", 2500.0, 2500.0, 2500.0),
        ("XAG/USD", 3210.0, 32.10, 32.10),
        ("WTI", 8074.0, 80.74, 80.74),
        ("BRENT", 6810.0, 68.10, 68.10),
        ("NATGAS", 2774.0, 2.774, 2.774),
    ],
)
def test_commodity_hybrid_normalizes_only_ig_tail_into_yahoo_family(
    symbol, ig_price, yf_price, expected,
):
    now = datetime(2026, 9, 7, 16, 10, tzinfo=UTC)
    native = _flat(datetime(2026, 9, 6, 17, 20, tzinfo=UTC), 260, 300, yf_price)
    recent = _flat(datetime(2026, 9, 7, 15, 0, tzinfo=UTC), 13, 300, ig_price)
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    yahoo.cached_candles.return_value = native
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router._persistent_ig_m5 = Mock(return_value=(recent, "FRESH"))
    router._valid_commodity_history = Mock(return_value=(True, "OK"))
    clock = Mock(wraps=datetime)
    clock.now.return_value = now

    with patch("market_analyst.provider_router._market_data.datetime", clock):
        stitched, reason = router._commodity_hybrid_history(
            symbol, Timeframe.M5, 260,
        )

    assert reason == "YFINANCE_BACKFILL_IG_M5_LIVE_TAIL"
    assert stitched is not None
    assert stitched[-1].close == pytest.approx(expected)
    assert stitched[-1].timestamp == recent[-1].timestamp


def test_index_h4_stitch_can_use_adjacent_boundary_when_weekend_has_no_overlap():
    now = datetime(2026, 9, 7, 16, 9, tzinfo=UTC)
    native = _flat(datetime(2026, 7, 20, 0, 0, tzinfo=UTC), 260, 14400, 1000.0)
    recent_m5 = _flat(datetime(2026, 9, 7, 8, 0, tzinfo=UTC), 96, 300, 1005.0)
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    ig.stream.dealing_status.return_value = {
        "price_connected": True,
        "new_entry_allowed": True,
        "delayed_price": True,
        "dealing_flag": "DEAL",
    }
    ig.candle_store.completed_candles.return_value = recent_m5
    ig._markets = {}
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now

    with patch("market_analyst.provider_router._market_data.datetime", clock):
        stitched, repaired = router._stitch_index_intraday_history(
            "NAS100", Timeframe.H4, native, 260,
        )

    assert repaired is True
    assert len(stitched) == 260
    assert stitched[-1].timestamp == datetime(2026, 9, 7, 12, 0, tzinfo=UTC)
    assert stitched[-1].close == pytest.approx(1005.0)
