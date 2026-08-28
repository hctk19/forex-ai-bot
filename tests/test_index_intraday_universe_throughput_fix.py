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
