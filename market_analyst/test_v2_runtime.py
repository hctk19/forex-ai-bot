from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import patch

from market_analyst.cooldown import PersistentCooldown
from market_analyst.decision import ExecutionQuality, decide
from market_analyst.market_data import TwelveDataRateLimited, TwelveDataUnavailable, TwelveDataV2Provider
from market_analyst.models import Timeframe, Decision
from market_analyst.news_macro import (
    AssetImpact, Direction, IntradayMarketState, NewsMacroContext,
)
from test_market_analyst_models import _aligned_trend, _bullish_structure, _candles
from market_analyst.context import ContextAssessment
from market_analyst.market_regime import RegimeAssessment
from market_analyst.models import MarketRegime
from market_analyst.runner import build_provider_snapshot
from market_analyst.app import scan_once


class V2RuntimeIntegrationTests(unittest.TestCase):
    def test_higher_timeframe_provider_cache_is_used(self):
        with TemporaryDirectory() as directory:
            provider = TwelveDataV2Provider("key", cache_path=Path(directory) / "cache.db")
            calls = []
            rows = _provider_rows()
            provider._get = lambda endpoint, params: calls.append(endpoint) or {"values": rows}
            provider.get_completed_candles("EUR/USD", Timeframe.DAILY, 2)
            provider.get_completed_candles("EUR/USD", Timeframe.DAILY, 2)
            self.assertEqual(["time_series"], calls)

    def test_persistent_cooldown_survives_new_instance(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.db"
            first = PersistentCooldown(path, 60)
            first.mark_sent("EUR/USD", "BUY", now=datetime(2026, 8, 12, tzinfo=UTC))
            second = PersistentCooldown(path, 60)
            self.assertFalse(second.allows("EUR/USD", "BUY", now=datetime(2026, 8, 12, 0, 30, tzinfo=UTC)))
            self.assertTrue(second.allows("EUR/USD", "SELL", now=datetime(2026, 8, 12, 0, 30, tzinfo=UTC)))

    def test_conflicting_news_macro_changes_buy_to_wait(self):
        now = datetime(2026, 8, 12, tzinfo=UTC)
        context = NewsMacroContext(
            "XAU/USD", True, (AssetImpact("XAU/USD", Direction.BEARISH, 80, "bearish evidence"),),
            (), (), (), IntradayMarketState("XAU/USD", 0, Direction.NEUTRAL, False, False, now, "test"),
            "Net bearish semantic evidence.", (),
        )
        result = decide(
            symbol="XAU/USD", created_at=now, price=110, trend=_aligned_trend(), structure=_bullish_structure(),
            regime=RegimeAssessment(MarketRegime.STRONG_TREND, 90, ()),
            context=ContextAssessment(10, 50, (), (), (), ()), execution=ExecutionQuality(90, True, True), news_macro=context,
        )
        self.assertEqual(Decision.WAIT, result.decision)


class TwelveDataRequestManagementTests(unittest.TestCase):
    def setUp(self):
        TwelveDataV2Provider.reset_global_state_for_tests()
        self.environment = patch.dict("os.environ", {
            "TWELVEDATA_REQUEST_DELAY_SEC": "0",
            "TWELVEDATA_MAX_RETRIES": "2",
            "TWELVEDATA_BACKOFF_BASE_SEC": "1",
            "TWELVEDATA_PROVIDER_COOLDOWN_SEC": "30",
        })
        self.environment.start()
        self.directory = TemporaryDirectory()

    def tearDown(self):
        self.directory.cleanup()
        self.environment.stop()
        TwelveDataV2Provider.reset_global_state_for_tests()

    def provider(self):
        return TwelveDataV2Provider("key", cache_path=Path(self.directory.name) / "cache.db")

    def test_normal_request(self):
        provider = self.provider()
        provider._perform_http_request = lambda request: {"status": "ok"}
        self.assertEqual("ok", provider._get("quote", {"symbol": "DXY"})["status"])

    def test_429_retry_then_success(self):
        provider = self.provider()
        outcomes = [_rate_limit(), {"status": "ok"}]
        provider._perform_http_request = lambda request: _raise_or_return(outcomes.pop(0))
        with patch("market_analyst.market_data.time.sleep") as sleeper:
            self.assertEqual("ok", provider._get("quote", {"symbol": "DXY"})["status"])
        sleeper.assert_called_once_with(1.0)

    def test_continuous_429_is_controlled_and_starts_global_cooldown(self):
        provider = self.provider()
        calls = []
        provider._perform_http_request = lambda request: calls.append(request) or _raise_or_return(_rate_limit())
        with patch("market_analyst.market_data.time.sleep"):
            with self.assertRaises(TwelveDataRateLimited):
                provider._get("quote", {"symbol": "DXY"})
        self.assertEqual(3, len(calls))
        with self.assertRaises(TwelveDataRateLimited):
            provider._get("quote", {"symbol": "VIX"})
        self.assertEqual(3, len(calls), "global cooldown must prevent another HTTP request")

    def test_retry_after_header_takes_priority(self):
        provider = self.provider()
        outcomes = [_rate_limit("7"), {"status": "ok"}]
        provider._perform_http_request = lambda request: _raise_or_return(outcomes.pop(0))
        with patch("market_analyst.market_data.time.sleep") as sleeper:
            provider._get("quote", {"symbol": "DXY"})
        sleeper.assert_called_once_with(7.0)

    def test_cache_hit_does_not_call_http(self):
        provider = self.provider()
        calls = []
        provider._perform_http_request = lambda request: calls.append(request) or {"values": _provider_rows()}
        provider.get_completed_candles("EUR/USD", Timeframe.H1, 2)
        provider.get_completed_candles("EUR/USD", Timeframe.H1, 2)
        self.assertEqual(1, len(calls))

    def test_two_scans_reuse_all_timeframe_caches(self):
        provider = self.provider()
        calls = []
        provider._perform_http_request = lambda request: calls.append(request.full_url) or {"values": _provider_rows()}
        build_provider_snapshot("EUR/USD", provider, limit=2)
        first_scan_calls = len(calls)
        build_provider_snapshot("EUR/USD", provider, limit=2)
        second_scan_calls = len(calls)
        self.assertEqual(6, first_scan_calls)
        self.assertEqual(first_scan_calls, second_scan_calls)
        htf_calls = [url for url in calls if any(token in url for token in ("1week", "1day", "4h"))]
        self.assertEqual(3, len(htf_calls))

    def test_persistent_cache_survives_provider_restart(self):
        provider = self.provider()
        provider._perform_http_request = lambda request: {"values": _provider_rows()}
        provider.get_completed_candles("EUR/USD", Timeframe.DAILY, 2)
        restarted = self.provider()
        restarted._perform_http_request = lambda request: self.fail("persistent cache should avoid HTTP")
        self.assertEqual(2, len(restarted.get_completed_candles("EUR/USD", Timeframe.DAILY, 2)))

    def test_missing_timeframe_cannot_produce_buy_or_sell(self):
        class UnavailableProvider:
            def get_completed_candles(self, symbol, timeframe, limit):
                raise TwelveDataUnavailable("mock outage")

        with patch("market_analyst.app.list_asset_profiles", return_value=(SimpleNamespace(symbol="EUR/USD"),)), \
             patch.dict("os.environ", {"V2_STATE_DIR": self.directory.name}):
            counts = scan_once(provider=UnavailableProvider(), articles=(), calendar=(), observations=())
        self.assertEqual(0, counts["BUY"])
        self.assertEqual(0, counts["SELL"])
        self.assertEqual(1, counts["DATA_UNAVAILABLE"])


def _provider_rows():
    return [
        {"datetime": "2026-08-12 01:00:00", "open": "10", "high": "11", "low": "9", "close": "10"},
        {"datetime": "2026-08-12 00:00:00", "open": "10", "high": "11", "low": "9", "close": "10"},
        {"datetime": "2026-08-11 23:00:00", "open": "10", "high": "11", "low": "9", "close": "10"},
    ]


def _rate_limit(retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return HTTPError("https://api.twelvedata.com", 429, "Too Many Requests", headers, None)


def _raise_or_return(value):
    if isinstance(value, Exception):
        raise value
    return value


if __name__ == "__main__":
    unittest.main()
