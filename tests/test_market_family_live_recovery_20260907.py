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


@pytest.mark.parametrize('delay,expected', [('0',2),('1',0)])
def test_price_tick_builder_keeps_only_realtime_m5_flow_when_chart_is_stale(tmp_path, monkeypatch, delay, expected):
    from types import SimpleNamespace
    from market_analyst.commodity_store import CommodityCandleStore
    from market_analyst.ig_streaming import IGStreamingManager

    monkeypatch.setenv("IG_PRICE_TICK_M5_FALLBACK", "true")
    monkeypatch.setenv("IG_CHART_PRICE_TICK_FALLBACK_AFTER_SEC", "600")
    store = CommodityCandleStore(database_url="", sqlite_path=tmp_path / "candles.sqlite3")
    manager = IGStreamingManager(SimpleNamespace(configured=False), store)
    manager._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    start = datetime(2026, 9, 7, 18, 0, tzinfo=UTC)

    def update(at, bid=2500.0, offer=2500.2):
        manager.handle_price_update("EPIC.GOLD", {
            "TIMESTAMP": str(int(at.timestamp() * 1000)),
            "BIDPRICE1": str(bid), "ASKPRICE1": str(offer),
            "DLG_FLAG": "EDIT", "DELAY": delay,
        }, received_at=at)

    update(start + timedelta(minutes=1))
    update(start + timedelta(minutes=6), 2501.0, 2501.2)
    update(start + timedelta(minutes=11), 2502.0, 2502.2)

    candles = store.completed_candles("XAU/USD", Timeframe.M5, 10)
    assert len(candles) == expected
    if expected:
        assert candles[0].timestamp == start
        assert candles[1].timestamp == start + timedelta(minutes=5)
    # V6.2: delayed or unknown PRICE is not canonical history. EDIT remains
    # prohibited for new entries even with realtime data.
    assert manager.reference("XAU/USD", now=start + timedelta(minutes=11)) is None


def test_index_h1_is_context_not_execution_freshness_when_m5_m15_are_fresh():
    from types import SimpleNamespace
    from market_analyst.app import _evaluate_snapshot_freshness

    now = datetime(2026, 9, 7, 19, 15, tzinfo=UTC)
    stamps = {
        Timeframe.M5: now - timedelta(minutes=5),
        Timeframe.M15: now - timedelta(minutes=15),
        Timeframe.H1: now - timedelta(hours=8),
    }
    snapshot = SimpleNamespace(series={
        tf: SimpleNamespace(latest=Candle(ts, 1, 1, 1, 1)) for tf, ts in stamps.items()
    })
    snapshot.get = lambda tf: snapshot.series[tf]

    class Provider:
        def freshness_metadata(self, _symbol, tf, _limit, *, freshness_limit_seconds=None):
            fresh = tf != Timeframe.H1
            return {
                "authoritative_data_fresh": fresh,
                "latest_candle_timestamp": stamps[tf],
                "expected_latest_completed_candle": stamps[tf] if fresh else now - timedelta(hours=1),
                "candle_age_seconds": (now - stamps[tf]).total_seconds(),
                "freshness_limit_seconds": freshness_limit_seconds,
                "market_open": True,
                "refresh_result": "TEST",
                "freshness_reason": "FRESH" if fresh else "STALE_CONTEXT",
            }

    result = _evaluate_snapshot_freshness(
        Provider(), "GER40", snapshot,
        {Timeframe.M5: 900, Timeframe.M15: 1800, Timeframe.H1: 7200}, now,
    )
    assert result["data_fresh"] is True
    assert result["evaluations"][Timeframe.H1].data_fresh is False
    assert result["reference"]["timeframe"] == Timeframe.M5.value


def test_commodity_snapshot_allows_h1_h4_context_outage_when_m5_m15_are_real(tmp_path, monkeypatch):
    from market_analyst.market_data import MarketDataUnavailable
    from market_analyst.runner import build_provider_snapshot

    monkeypatch.setenv("COMMODITY_HTF_CONTEXT_OPTIONAL", "true")
    start = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)

    class Provider:
        def is_commodity_symbol(self, symbol):
            return symbol == "XAU/USD"
        def get_completed_candles(self, symbol, timeframe, limit, **kwargs):
            if timeframe in {Timeframe.H1, Timeframe.H4}:
                raise MarketDataUnavailable("IG historical unavailable")
            seconds = {
                Timeframe.M5: 300, Timeframe.M15: 900,
                Timeframe.DAILY: 86400, Timeframe.WEEKLY: 604800,
            }[timeframe]
            return _flat(start, limit, seconds, 2500.0)
        def record_analyzer_rows(self, symbol, rows):
            pass
        def effective_provider_name(self, symbol, timeframe=None):
            return "ig" if timeframe in {Timeframe.M5, Timeframe.M15} else "yfinance"

    snapshot = build_provider_snapshot("XAU/USD", Provider())
    assert Timeframe.M5 in snapshot.series
    assert Timeframe.M15 in snapshot.series
    assert Timeframe.H1 not in snapshot.series
    assert Timeframe.H4 not in snapshot.series



def test_commodity_snapshot_allows_d1_h4_context_outage_when_m5_m15_h1_w1_are_real(tmp_path, monkeypatch):
    from market_analyst.market_data import MarketDataUnavailable
    from market_analyst.runner import build_provider_snapshot

    monkeypatch.setenv("COMMODITY_D1_H4_CONTEXT_OPTIONAL", "true")
    start = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)

    class Provider:
        def is_commodity_symbol(self, symbol):
            return symbol == "XAU/USD"
        def get_completed_candles(self, symbol, timeframe, limit, **kwargs):
            if timeframe in {Timeframe.DAILY, Timeframe.H4}:
                raise MarketDataUnavailable("context unavailable")
            seconds = {
                Timeframe.M5: 300, Timeframe.M15: 900,
                Timeframe.H1: 3600, Timeframe.WEEKLY: 604800,
            }[timeframe]
            return _flat(start, limit, seconds, 2500.0)
        def record_analyzer_rows(self, symbol, rows):
            pass
        def effective_provider_name(self, symbol, timeframe=None):
            return "ig" if timeframe in {Timeframe.M5, Timeframe.M15, Timeframe.H1} else "yfinance"

    snapshot = build_provider_snapshot("XAU/USD", Provider())
    assert Timeframe.M5 in snapshot.series
    assert Timeframe.M15 in snapshot.series
    assert Timeframe.H1 in snapshot.series
    assert Timeframe.WEEKLY in snapshot.series
    assert Timeframe.DAILY not in snapshot.series
    assert Timeframe.H4 not in snapshot.series

def test_web_and_trade_defaults_leave_headroom_for_strict_json_schema():
    from pathlib import Path
    web = Path("market_analyst/web_research.py").read_text()
    trade = Path("market_analyst/trade_ai.py").read_text()
    assert '"OPENAI_WEB_MAX_OUTPUT_TOKENS_PER_CALL", "4500"' in web
    assert '"OPENAI_TRADE_MAX_OUTPUT_TOKENS_PER_CALL", "1600"' in trade


def test_index_snapshot_allows_h4_context_outage_when_execution_and_daily_context_are_real(monkeypatch):
    from market_analyst.market_data import MarketDataUnavailable
    from market_analyst.runner import build_provider_snapshot

    monkeypatch.setenv("INDEX_H4_CONTEXT_OPTIONAL", "true")
    start = datetime(2026, 8, 1, 0, 0, tzinfo=UTC)

    class Provider:
        def is_commodity_symbol(self, symbol):
            return False
        def is_index_symbol(self, symbol):
            return symbol == "NAS100"
        def get_completed_candles(self, symbol, timeframe, limit, **kwargs):
            if timeframe == Timeframe.H4:
                raise MarketDataUnavailable("IG H4 context unavailable")
            seconds = {
                Timeframe.M5: 300, Timeframe.M15: 900, Timeframe.H1: 3600,
                Timeframe.DAILY: 86400, Timeframe.WEEKLY: 604800,
            }[timeframe]
            return _flat(start, limit, seconds, 25000.0)
        def record_analyzer_rows(self, symbol, rows):
            pass
        def effective_provider_name(self, symbol, timeframe=None):
            return "yfinance"

    snapshot = build_provider_snapshot("NAS100", Provider())
    assert Timeframe.M5 in snapshot.series
    assert Timeframe.M15 in snapshot.series
    assert Timeframe.H1 in snapshot.series
    assert Timeframe.DAILY in snapshot.series
    assert Timeframe.WEEKLY in snapshot.series
    assert Timeframe.H4 not in snapshot.series


def test_index_resampled_metadata_uses_ig_dealing_truth_not_yahoo_session(monkeypatch):
    from market_analyst.provider_router import HybridMarketDataProvider

    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    ig.stream.dealing_status.return_value = {
        "price_connected": True,
        "new_entry_allowed": True,
        "delayed_price": True,
        "dealing_flag": "DEAL",
    }
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    now = datetime.now(UTC)
    latest = now - timedelta(minutes=10)
    router._derived_series[("GER40", Timeframe.M15)] = _flat(latest, 1, 900, 24000.0)
    router._effective_sources[("GER40", Timeframe.M15)] = "ig_persistent_yfinance_backfill"

    base = {
        "authoritative_data_fresh": False,
        "latest_candle_timestamp": latest,
        "expected_latest_completed_candle": latest,
        "candle_age_seconds": 600.0,
        "freshness_limit_seconds": 1800,
        "market_open": False,
        "refresh_result": "TEST",
        "freshness_reason": "YAHOO_SESSION_CLOSED",
    }
    yahoo.freshness_metadata.return_value = dict(base)
    router._routes["GER40"] = yahoo

    with patch("market_analyst.provider_router._yahoo_market_is_open", return_value=False):
        metadata = router.freshness_metadata(
            "GER40", Timeframe.M15, 1, freshness_limit_seconds=1800,
        )

    assert metadata["market_open"] is True
    assert metadata["authoritative_data_fresh"] is True
