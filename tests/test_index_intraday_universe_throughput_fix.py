"""Regressions for index freshness recovery and the active 48-asset universe."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import pytest

from market_analyst.assets import list_asset_profiles
from market_analyst.ig_provider import IGUnavailable
from market_analyst.ig_streaming import IG_INDEX_STREAM_SYMBOLS, IG_STREAM_SYMBOLS
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import (
    HybridMarketDataProvider, IG_INDEX_INTRADAY_ASSETS,
)
from market_analyst.yfinance_provider import YFINANCE_SYMBOLS, YFinanceProvider


def _candles(count: int, timeframe: Timeframe) -> tuple[Candle, ...]:
    seconds = {
        Timeframe.M5: 300, Timeframe.M15: 900, Timeframe.H1: 3600,
    }[timeframe]
    start = datetime(2026, 8, 25, tzinfo=UTC)
    return tuple(
        Candle(
            start + timedelta(seconds=seconds * index),
            100 + index, 101 + index, 99 + index, 100.5 + index,
        )
        for index in range(count)
    )


def _flat_candles(start: datetime, count: int, seconds: int, price: float):
    return tuple(
        Candle(
            start + timedelta(seconds=seconds * index),
            price, price + 1, price - 1, price,
        )
        for index in range(count)
    )


def test_native_yahoo_candle_uses_close_age_and_reports_stale_refresh_truth():
    now = datetime(2026, 8, 26, 14, 54, 14, tzinfo=UTC)
    latest_open = datetime(2026, 8, 26, 14, 35, tzinfo=UTC)
    with TemporaryDirectory() as directory:
        provider = YFinanceProvider(cache_path=f"{directory}/yf.sqlite3")
        provider._write_cache(
            "GER40", Timeframe.M5, 2,
            (
                Candle(latest_open - timedelta(minutes=5), 100, 101, 99, 100.5),
                Candle(latest_open, 100.5, 101.5, 100, 101),
            ),
        )
        provider._scan_refresh[("GER40", Timeframe.M5)] = "SUCCESS"
        clock = Mock(wraps=datetime)
        clock.now.return_value = now
        with patch("market_analyst.yfinance_provider.datetime", clock):
            metadata = provider.freshness_metadata(
                "GER40", Timeframe.M5, 2, freshness_limit_seconds=900,
            )

    assert metadata["refresh_result"] == "STALE_AFTER_REFRESH"
    assert metadata["authoritative_data_fresh"] is True
    assert metadata["candle_age_seconds"] == pytest.approx(854.0)


def test_index_intraday_prefers_ig_canonical_history():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    expected = _candles(260, Timeframe.M5)
    ig.get_completed_candles.return_value = expected
    router = HybridMarketDataProvider(twelve, yahoo, ig)

    actual = router.get_completed_candles("NAS100", Timeframe.M5, 260)

    assert actual == expected
    assert router.effective_provider_name("NAS100", Timeframe.M5) == "ig"
    yahoo.get_completed_candles.assert_not_called()


def test_index_m5_uses_fresh_persisted_stream_before_historical_rest():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    expected = _candles(260, Timeframe.M5)
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router._persistent_ig_m5 = Mock(return_value=(expected, "EXPECTED_COMPLETED_CANDLE"))

    actual = router.get_completed_candles("GER40", Timeframe.M5, 260)

    assert actual == expected
    assert router.effective_provider_name("GER40", Timeframe.M5) == "ig_persistent"
    ig.get_completed_candles.assert_not_called()
    yahoo.get_completed_candles.assert_not_called()


def test_index_persistent_m5_uses_ig_freshness_not_yahoo_freshness():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router._effective_sources[("NAS100", Timeframe.M5)] = "ig_persistent"
    ig.freshness_metadata.return_value = {
        "authoritative_data_fresh": True,
        "data_fresh": True,
        "market_open": True,
        "freshness_reason": "FRESH",
    }

    metadata = router.freshness_metadata(
        "NAS100", Timeframe.M5, 260, freshness_limit_seconds=900,
    )

    assert metadata["authoritative_data_fresh"] is True
    assert metadata["market_open"] is True
    assert metadata["effective_provider"] == "ig_persistent"
    ig.freshness_metadata.assert_called_once_with(
        "NAS100", Timeframe.M5, 260, freshness_limit_seconds=900,
    )
    yahoo.freshness_metadata.assert_not_called()


def test_delayed_index_accepts_only_one_completed_m5_boundary_with_live_dealing():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router._effective_sources[("NAS100", Timeframe.M5)] = "ig_persistent"
    latest = datetime(2026, 8, 28, 4, 30, tzinfo=UTC)
    expected = latest + timedelta(minutes=5)
    ig.stream.dealing_status.return_value = {
        "price_connected": True,
        "new_entry_allowed": True,
        "delayed_price": True,
        "dealing_flag": "DEAL",
    }
    ig.freshness_metadata.return_value = {
        "latest_candle_timestamp": latest,
        "expected_latest_completed_candle": expected,
        "candle_age_seconds": 419.0,
        "authoritative_data_fresh": False,
        "data_fresh": False,
        "market_open": True,
        "freshness_reason": "MISSING_EXPECTED_COMPLETED_M5",
    }

    metadata = router.freshness_metadata(
        "NAS100", Timeframe.M5, 260, freshness_limit_seconds=3600,
    )

    assert metadata["authoritative_data_fresh"] is True
    assert metadata["freshness_reason"] == "IG_DELAYED_ONE_BAR_COMPLETED_M5"
    assert metadata["refresh_result"] == "IG_DELAYED_ONE_BAR_VALID"
    assert metadata["source"] == "IG_PERSISTENT_DELAYED_M5"


def test_delayed_index_never_accepts_two_missing_m5_boundaries():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router._effective_sources[("GER40", Timeframe.M5)] = "ig_persistent"
    latest = datetime(2026, 8, 28, 4, 25, tzinfo=UTC)
    ig.stream.dealing_status.return_value = {
        "price_connected": True,
        "new_entry_allowed": True,
        "delayed_price": True,
        "dealing_flag": "DEAL",
    }
    ig.freshness_metadata.return_value = {
        "latest_candle_timestamp": latest,
        "expected_latest_completed_candle": latest + timedelta(minutes=10),
        "candle_age_seconds": 700.0,
        "authoritative_data_fresh": False,
        "data_fresh": False,
        "market_open": True,
        "freshness_reason": "MISSING_EXPECTED_COMPLETED_M5",
    }

    metadata = router.freshness_metadata(
        "GER40", Timeframe.M5, 260, freshness_limit_seconds=3600,
    )

    assert metadata["authoritative_data_fresh"] is False
    assert metadata["freshness_reason"] == "MISSING_EXPECTED_COMPLETED_M5"


@pytest.mark.parametrize(
    ("timeframe", "native_start", "native_seconds", "expected_latest"),
    (
        (
            Timeframe.M15,
            datetime(2026, 8, 25, 3, 0, tzinfo=UTC),
            900,
            datetime(2026, 8, 28, 5, 0, tzinfo=UTC),
        ),
        (
            Timeframe.H1,
            datetime(2026, 8, 17, 0, 30, tzinfo=UTC),
            3600,
            datetime(2026, 8, 28, 4, 0, tzinfo=UTC),
        ),
    ),
)
def test_index_intraday_stitches_current_ig_segment_onto_yahoo_ema_history(
    timeframe, native_start, native_seconds, expected_latest,
):
    now = datetime(2026, 8, 28, 5, 27, tzinfo=UTC)
    native = _flat_candles(native_start, 260, native_seconds, 1000.0)
    recent_m5 = _flat_candles(
        datetime(2026, 8, 27, 0, 40, tzinfo=UTC), 345, 300, 1010.0,
    )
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
            "NAS100", timeframe, native, 260,
        )

        # Production replay: the native Yahoo tail can be many hours stale,
        # but the exact series selected for analysis now ends in current IG
        # M5-derived candles.  Central freshness must judge that selected tail,
        # not revert to the stale Yahoo metadata.
        router._effective_sources[("NAS100", timeframe)] = (
            "ig_persistent_yfinance_backfill"
        )
        yahoo.freshness_metadata.return_value = {
            "latest_candle_timestamp": datetime(2026, 8, 27, 19, 45, tzinfo=UTC),
            "authoritative_data_fresh": False,
            "data_fresh": False,
            "market_open": False,
            "freshness_reason": "STALE_AFTER_REFRESH",
        }
        metadata = router.freshness_metadata(
            "NAS100", timeframe, 260, freshness_limit_seconds=7200,
        )

    assert repaired is True
    assert len(stitched) == 260
    assert stitched[-1].timestamp == expected_latest
    assert stitched[-1].close == pytest.approx(1010.0)
    assert stitched[0].close == pytest.approx(1010.0)
    assert router._derived_series[("NAS100", timeframe)] == stitched
    assert metadata["latest_candle_timestamp"] == expected_latest
    assert metadata["authoritative_data_fresh"] is True
    assert metadata["data_fresh"] is True
    assert metadata["resampled"] is True
    assert metadata["refresh_result"] == "M5_RESAMPLE_SUCCESS"


def test_index_intraday_stitch_refuses_unvalidated_price_family():
    now = datetime(2026, 8, 28, 5, 27, tzinfo=UTC)
    native = _flat_candles(
        datetime(2026, 8, 25, 3, 0, tzinfo=UTC), 260, 900, 1000.0,
    )
    recent_m5 = _flat_candles(
        datetime(2026, 8, 27, 0, 40, tzinfo=UTC), 345, 300, 1500.0,
    )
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
            "GER40", Timeframe.M15, native, 260,
        )

    assert repaired is False
    assert stitched == native


@pytest.mark.parametrize(
    ("timeframe", "native_start", "native_seconds", "latest_derived", "freshness_limit"),
    (
        (
            Timeframe.M15,
            datetime(2026, 8, 25, 3, 0, tzinfo=UTC),
            900,
            datetime(2026, 8, 28, 6, 30, tzinfo=UTC),
            1800,
        ),
        (
            Timeframe.H1,
            datetime(2026, 8, 17, 0, 30, tzinfo=UTC),
            3600,
            datetime(2026, 8, 28, 5, 0, tzinfo=UTC),
            7200,
        ),
    ),
)
def test_hour_boundary_accepts_only_one_target_bucket_when_ig_is_one_m5_late(
    timeframe, native_start, native_seconds, latest_derived, freshness_limit,
):
    """Replay the 07:01 production failure without blessing stale Yahoo data."""
    now = datetime(2026, 8, 28, 7, 1, tzinfo=UTC)
    native = _flat_candles(native_start, 260, native_seconds, 1000.0)
    latest_m5 = datetime(2026, 8, 28, 6, 50, tzinfo=UTC)
    recent_m5 = _flat_candles(
        latest_m5 - timedelta(minutes=5 * 365), 366, 300, 1010.0,
    )
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    ig.stream.dealing_status.return_value = {
        "price_connected": True,
        "new_entry_allowed": True,
        "delayed_price": True,
        "dealing_flag": "DEAL",
    }
    ig.candle_store.completed_candles.return_value = recent_m5
    ig._markets = {}
    yahoo.freshness_metadata.return_value = {
        "latest_candle_timestamp": datetime(2026, 8, 27, 19, 45, tzinfo=UTC),
        "authoritative_data_fresh": False,
        "data_fresh": False,
        "market_open": False,
        "freshness_reason": "STALE_AFTER_REFRESH",
    }
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    clock = Mock(wraps=datetime)
    clock.now.return_value = now

    with patch("market_analyst.provider_router._market_data.datetime", clock):
        stitched, repaired = router._stitch_index_intraday_history(
            "NAS100", timeframe, native, 260,
        )
        router._effective_sources[("NAS100", timeframe)] = (
            "ig_persistent_yfinance_backfill"
        )
        metadata = router.freshness_metadata(
            "NAS100", timeframe, 260,
            freshness_limit_seconds=freshness_limit,
        )

    assert repaired is True
    assert stitched[-1].timestamp == latest_derived
    assert metadata["latest_candle_timestamp"] == latest_derived
    assert metadata["authoritative_data_fresh"] is True
    assert metadata["data_fresh"] is True


def test_hour_boundary_never_accepts_two_missing_m5_bars():
    now = datetime(2026, 8, 28, 7, 1, tzinfo=UTC)
    native = _flat_candles(
        datetime(2026, 8, 25, 3, 0, tzinfo=UTC), 260, 900, 1000.0,
    )
    latest_m5 = datetime(2026, 8, 28, 6, 45, tzinfo=UTC)
    recent_m5 = _flat_candles(
        latest_m5 - timedelta(minutes=5 * 364), 365, 300, 1010.0,
    )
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
            "NAS100", Timeframe.M15, native, 260,
        )

    assert repaired is False
    assert stitched == native


def test_index_freshness_uses_exact_selected_series_not_missing_yahoo_cache_key():
    """Replay latest=expected but authoritative=false from production."""
    now = datetime(2026, 8, 28, 7, 25, tzinfo=UTC)
    selected = _flat_candles(
        datetime(2026, 8, 25, 14, 15, tzinfo=UTC), 260, 900, 1000.0,
    )
    assert selected[-1].timestamp == datetime(2026, 8, 28, 7, 0, tzinfo=UTC)
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    yahoo.freshness_metadata.return_value = {
        "authoritative_data_fresh": False,
        "data_fresh": False,
        "market_open": True,
        "freshness_reason": "LATEST_CANDLE_MISSING",
    }
    ig.stream.dealing_status.return_value = {
        "price_connected": True,
        "new_entry_allowed": True,
        "delayed_price": True,
        "dealing_flag": "DEAL",
    }
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router.begin_scan(1)
    router._effective_sources[("GER40", Timeframe.M15)] = "yfinance"
    router._store_scan_candles(
        "GER40", Timeframe.M15, 260, selected, yahoo, {},
    )
    clock = Mock(wraps=datetime)
    clock.now.return_value = now

    with patch("market_analyst.provider_router._market_data.datetime", clock):
        metadata = router.freshness_metadata(
            "GER40", Timeframe.M15, 260, freshness_limit_seconds=1800,
        )

    assert metadata["selected_series"] is True
    assert metadata["latest_candle_timestamp"] == selected[-1].timestamp
    assert metadata["authoritative_data_fresh"] is True
    assert metadata["data_fresh"] is True
    assert metadata["refresh_result"] == "SELECTED_SERIES_FRESHNESS"


def test_index_selected_series_truth_does_not_bless_stale_snapshot():
    now = datetime(2026, 8, 28, 7, 25, tzinfo=UTC)
    stale = _flat_candles(
        datetime(2026, 8, 24, 22, 45, tzinfo=UTC), 260, 900, 1000.0,
    )
    assert stale[-1].timestamp == datetime(2026, 8, 27, 15, 30, tzinfo=UTC)
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    yahoo.freshness_metadata.return_value = {
        "authoritative_data_fresh": True,
        "data_fresh": True,
        "market_open": True,
    }
    ig.stream.dealing_status.return_value = {
        "price_connected": True,
        "new_entry_allowed": True,
        "delayed_price": True,
        "dealing_flag": "DEAL",
    }
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router.begin_scan(1)
    router._effective_sources[("GER40", Timeframe.M15)] = "yfinance"
    router._store_scan_candles(
        "GER40", Timeframe.M15, 260, stale, yahoo, {},
    )
    clock = Mock(wraps=datetime)
    clock.now.return_value = now

    with patch("market_analyst.provider_router._market_data.datetime", clock):
        metadata = router.freshness_metadata(
            "GER40", Timeframe.M15, 260, freshness_limit_seconds=1800,
        )

    assert metadata["selected_series"] is True
    assert metadata["authoritative_data_fresh"] is False
    assert metadata["data_fresh"] is False


def test_index_m15_uses_resampled_persisted_stream_before_historical_rest():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    expected = _candles(260, Timeframe.M15)
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router._persistent_ig_m15 = Mock(return_value=(expected, "SUCCESS"))

    actual = router.get_completed_candles("NAS100", Timeframe.M15, 260)

    assert actual == expected
    assert router.effective_provider_name("NAS100", Timeframe.M15) == "ig_persistent"
    ig.get_completed_candles.assert_not_called()
    yahoo.get_completed_candles.assert_not_called()


def test_index_persisted_shortage_still_uses_existing_safe_fallback_chain():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    expected = _candles(260, Timeframe.M5)
    ig.get_completed_candles.side_effect = IGUnavailable("historical circuit open")
    yahoo.get_completed_candles.return_value = expected
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router._persistent_ig_m5 = Mock(return_value=(None, "INSUFFICIENT_COMPLETED_CANDLES"))

    actual = router.get_completed_candles("SPX500", Timeframe.M5, 260)

    assert actual == expected
    assert router.effective_provider_name("SPX500", Timeframe.M5) == "yfinance"


def test_index_intraday_falls_back_to_yahoo_when_ig_is_unavailable():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    expected = _candles(260, Timeframe.H1)
    ig.get_completed_candles.side_effect = IGUnavailable("allowance")
    yahoo.get_completed_candles.return_value = expected
    router = HybridMarketDataProvider(twelve, yahoo, ig)

    actual = router.get_completed_candles("US30", Timeframe.H1, 260)

    assert actual == expected
    assert router.effective_provider_name("US30", Timeframe.H1) == "yfinance"


def test_active_universe_and_provider_catalogue_match_replacement_decision():
    symbols = {profile.symbol for profile in list_asset_profiles()}
    assert len(symbols) == 48
    assert {"BTC/USD", "ETH/USD"}.isdisjoint(symbols)
    assert {"EUR/NOK", "GBP/SEK"}.issubset(symbols)
    assert YFINANCE_SYMBOLS["EUR/NOK"] == "EURNOK=X"
    assert YFINANCE_SYMBOLS["GBP/SEK"] == "GBPSEK=X"


def test_major_stale_indices_are_covered_by_ig_stream_and_router():
    assert IG_INDEX_INTRADAY_ASSETS == frozenset(IG_INDEX_STREAM_SYMBOLS)
    assert IG_INDEX_INTRADAY_ASSETS.issubset(IG_STREAM_SYMBOLS)


def test_index_intraday_fallback_records_yahoo_not_ig():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    ig.get_completed_candles.side_effect = IGUnavailable("allowance")
    expected = _candles(260, Timeframe.M5)
    yahoo.get_completed_candles.return_value = expected
    router = HybridMarketDataProvider(twelve, yahoo, ig)

    actual = router.get_completed_candles("GER40", Timeframe.M5, 260)

    assert actual == expected
    assert router.effective_provider_name("GER40", Timeframe.M5) == "yfinance"


def test_index_intraday_route_can_be_disabled(monkeypatch):
    monkeypatch.setenv("IG_INDEX_INTRADAY_ENABLED", "false")
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    expected = _candles(260, Timeframe.M5)
    yahoo.get_completed_candles.return_value = expected
    router = HybridMarketDataProvider(twelve, yahoo, ig)

    assert router.get_completed_candles("SPX500", Timeframe.M5, 260) == expected
    ig.get_completed_candles.assert_not_called()


def test_all_configured_cash_indexes_are_in_stream_recovery_universe():
    expected = {"GER40", "UK100", "US30", "NAS100", "SPX500", "JPN225", "FRA40", "EU50", "AUS200", "HK50"}
    assert expected <= set(IG_INDEX_STREAM_SYMBOLS)
    assert expected <= IG_INDEX_INTRADAY_ASSETS


def test_index_m5_yahoo_backfill_can_be_stitched_to_fresh_ig_tail():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    now = datetime(2026, 9, 7, 14, 0, tzinfo=UTC)
    # Yahoo owns deep history; the broker owns the current completed M5 tail.
    native = _flat_candles(now - timedelta(minutes=5 * 265), 260, 300, 100.0)
    tail = _flat_candles(now - timedelta(minutes=5 * 40), 40, 300, 101.0)
    ig.stream.dealing_status.return_value = {
        "price_connected": True, "new_entry_allowed": True, "delayed_price": True,
    }
    ig.candle_store.completed_candles.return_value = tail
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    with patch("market_analyst.provider_router._market_data.datetime", clock):
        stitched, ok = router._stitch_index_intraday_history("NAS100", Timeframe.M5, native, 260)
    assert ok is True
    assert len(stitched) >= 200
    assert stitched[-1].timestamp == tail[-1].timestamp


def test_index_h4_stitch_fails_closed_without_enough_real_ig_m5_history():
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    now = datetime(2026, 9, 7, 14, 0, tzinfo=UTC)
    native = _flat_candles(now - timedelta(hours=4 * 260), 260, 14400, 100.0)
    tail = _flat_candles(now - timedelta(minutes=5 * 40), 40, 300, 101.0)
    ig.stream.dealing_status.return_value = {
        "price_connected": True, "new_entry_allowed": True, "delayed_price": True,
    }
    ig.candle_store.completed_candles.return_value = tail
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    with patch("market_analyst.provider_router._market_data.datetime", clock):
        stitched, ok = router._stitch_index_intraday_history("GER40", Timeframe.H4, native, 260)
    assert ok is False
    assert stitched == native


def test_index_m15_stitch_accepts_single_current_completed_ig_bucket_after_reconnect():
    """A current exact M15 bucket must not be rejected only because IG has <2 M15 buckets."""
    now = datetime(2026, 9, 10, 23, 27, tzinfo=UTC)
    native = _flat_candles(
        datetime(2026, 9, 8, 3, 0, tzinfo=UTC), 260, 900, 1000.0,
    )
    # Simulates production after a stream reconnect: five completed M5 rows
    # exist, enough for exactly one complete 23:00 M15 candle.  The 23:15
    # bucket is intentionally incomplete and must not be used.
    recent_m5 = _flat_candles(
        datetime(2026, 9, 10, 23, 0, tzinfo=UTC), 5, 300, 1010.0,
    )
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
            "US30", Timeframe.M15, native, 260,
        )

    assert repaired is True
    assert len(stitched) == 260
    assert stitched[-1].timestamp == datetime(2026, 9, 10, 23, 0, tzinfo=UTC)
    assert stitched[-1].close == pytest.approx(1010.0)
    assert router._derived_series[("US30", Timeframe.M15)] == stitched


def test_index_m15_single_old_bucket_is_not_accepted_as_delayed_boundary_repair():
    """One derived M15 row may repair only the exact current bucket, never a stale prior bucket."""
    now = datetime(2026, 9, 10, 23, 31, tzinfo=UTC)
    native = _flat_candles(
        datetime(2026, 9, 8, 3, 0, tzinfo=UTC), 260, 900, 1000.0,
    )
    # Only 23:00 can be completed; expected M15 is 23:15 at 23:31.
    recent_m5 = _flat_candles(
        datetime(2026, 9, 10, 23, 0, tzinfo=UTC), 4, 300, 1010.0,
    )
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
            "GER40", Timeframe.M15, native, 260,
        )

    assert repaired is False
    assert stitched == native
