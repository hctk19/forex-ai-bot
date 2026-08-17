from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import MagicMock, patch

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
from market_analyst.request_budget import RequestBudget, RequestBudgetExhausted
from market_analyst.runner import PrescanCandidate
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.yfinance_provider import YFINANCE_SYMBOLS, YFinanceProvider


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
            self.assertFalse(second.allows("EUR/USD", "SELL", now=datetime(2026, 8, 12, 0, 30, tzinfo=UTC)))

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
        self.assertEqual(2, len(calls))
        with self.assertRaises(TwelveDataRateLimited):
            provider._get("quote", {"symbol": "VIX"})
        self.assertEqual(2, len(calls), "global cooldown must prevent another HTTP request")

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

    def test_global_macro_snapshot_is_cached_not_repeated_per_asset(self):
        provider = self.provider()
        calls = []
        provider._perform_http_request = lambda request: calls.append(request.full_url) or {"close": "100", "previous_close": "99"}
        for _asset in ("EUR/USD", "GBP/USD", "XAU/USD"):
            for macro_symbol in ("DXY", "US10Y", "VIX"):
                provider.macro_observation(macro_symbol)
        self.assertEqual(3, len(calls))

    def test_missing_timeframe_cannot_produce_buy_or_sell(self):
        class UnavailableProvider:
            def claim_refresh_slot(self, key, interval):
                return True
            def cache_fetched_at(self, symbol, timeframe, limit):
                return None
            def cached_candles(self, symbol, timeframe, limit, allow_stale=True):
                return None
            def get_completed_candles(self, symbol, timeframe, limit, **kwargs):
                raise TwelveDataUnavailable("mock outage")

        with patch("market_analyst.app.list_asset_profiles", return_value=(SimpleNamespace(symbol="EUR/USD"),)), \
             patch.dict("os.environ", {"V2_STATE_DIR": self.directory.name}):
            counts = scan_once(provider=UnavailableProvider(), articles=(), calendar=(), observations=())
        self.assertEqual(0, counts["BUY"])
        self.assertEqual(0, counts["SELL"])
        self.assertEqual(1, counts["DATA_UNAVAILABLE"])


class RequestBudgetTests(unittest.TestCase):
    def test_operational_budget_never_exceeds_650(self):
        with TemporaryDirectory() as directory:
            budget = RequestBudget(Path(directory) / "budget.db", daily_limit=800, operational_budget=650)
            for _ in range(650):
                budget.consume()
            with self.assertRaises(RequestBudgetExhausted):
                budget.consume()
            snapshot = budget.snapshot()
        self.assertEqual(650, snapshot.used_operational)
        self.assertEqual(150, snapshot.remaining_today)

    def test_hard_limit_never_exceeds_800(self):
        with TemporaryDirectory() as directory:
            budget = RequestBudget(Path(directory) / "budget.db", daily_limit=800, operational_budget=650)
            for _ in range(650):
                budget.consume()
            for _ in range(150):
                budget.consume(reserved=True)
            with self.assertRaises(RequestBudgetExhausted):
                budget.consume(reserved=True)
            snapshot = budget.snapshot()
        self.assertEqual(800, snapshot.used_today)
        self.assertEqual(0, snapshot.remaining_today)

    def test_budget_survives_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "budget.db"
            RequestBudget(path, daily_limit=800, operational_budget=650).consume()
            restarted = RequestBudget(path, daily_limit=800, operational_budget=650)
            self.assertEqual(1, restarted.snapshot().used_today)

    def test_budget_exhaustion_prevents_http(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "TWELVEDATA_DAILY_LIMIT": "1", "TWELVEDATA_DAILY_BUDGET": "1",
            "TWELVEDATA_REQUEST_DELAY_SEC": "0",
        }):
            provider = TwelveDataV2Provider("key", cache_path=Path(directory) / "cache.db")
            calls = []
            provider._perform_http_request = lambda request: calls.append(request) or {"status": "ok"}
            provider._get("quote", {"symbol": "DXY"})
            with self.assertRaises(TwelveDataUnavailable):
                provider._get("quote", {"symbol": "VIX"})
        self.assertEqual(1, len(calls))


class FullUniverseScanTests(unittest.TestCase):
    def test_all_38_assets_enter_the_scan(self):
        provider = MagicMock()
        provider.scan_metrics.return_value = {"cache_hits": 0, "cache_misses": 0, "http_requests": 0, "429_count": 0}
        provider.budget_snapshot.return_value = SimpleNamespace(used_operational=0, operational_budget=650, operational_remaining=650, used_today=0, remaining_today=800)
        profiles = tuple(SimpleNamespace(symbol=f"ASSET{i}", preferred_timeframes=(Timeframe.H1,)) for i in range(38))
        visited = []
        def unavailable(symbol, provider, **kwargs):
            visited.append(symbol)
            raise TwelveDataUnavailable("mock")
        with patch("market_analyst.app.list_asset_profiles", return_value=profiles), \
             patch("market_analyst.app.build_provider_snapshot", side_effect=unavailable):
            counts = scan_once(provider=provider, articles=(), calendar=(), observations=())
        self.assertEqual(38, len(visited))
        self.assertEqual(38, counts["DATA_UNAVAILABLE"])


class HybridProviderRoutingTests(unittest.TestCase):
    def test_required_assets_route_to_the_correct_provider(self):
        twelve = MagicMock()
        yahoo = MagicMock()
        router = HybridMarketDataProvider(twelve, yahoo)
        for symbol in ("XAU/USD", "XAG/USD", "WTI", "BRENT"):
            self.assertIs(twelve, router.provider_for(symbol), symbol)
        self.assertIs(yahoo, router.provider_for("NATGAS"))
        for symbol in ("EUR/USD", "GBP/USD", "USD/JPY", "GER40", "NAS100", "US30", "SPX500", "UK100", "JPN225"):
            self.assertIs(yahoo, router.provider_for(symbol), symbol)

    def test_xau_spot_never_has_a_yfinance_futures_mapping(self):
        self.assertNotIn("XAU/USD", YFINANCE_SYMBOLS)
        self.assertNotIn("GC=F", YFINANCE_SYMBOLS.values())
        router = HybridMarketDataProvider(MagicMock(), MagicMock())
        self.assertEqual("twelvedata", router.provider_name("XAU/USD"))

    def test_yfinance_requests_do_not_consume_twelvedata_budget(self):
        twelve = MagicMock()
        yahoo = MagicMock()
        yahoo.get_completed_candles.return_value = ()
        router = HybridMarketDataProvider(twelve, yahoo)
        router.get_completed_candles("EUR/USD", Timeframe.H1, 260)
        twelve.get_completed_candles.assert_not_called()
        twelve.budget.consume.assert_not_called()

    def test_yfinance_excludes_the_live_candle_and_second_call_hits_cache(self):
        import pandas as pd
        with TemporaryDirectory() as directory:
            provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
            index = pd.DatetimeIndex([now - timedelta(hours=2), now])
            frame = pd.DataFrame({"Open": [10, 11], "High": [11, 12], "Low": [9, 10], "Close": [10.5, 11.5], "Volume": [1, 1]}, index=index)
            calls = []
            provider._download = lambda ticker, interval, period: calls.append(ticker) or frame.copy()
            first = provider.get_completed_candles("EUR/USD", Timeframe.H1, 1)
            second = provider.get_completed_candles("EUR/USD", Timeframe.H1, 1)
        self.assertEqual(1, len(first))
        self.assertEqual(now - timedelta(hours=2), first[0].timestamp)
        self.assertEqual(first, second)
        self.assertEqual(["EURUSD=X"], calls)

    def test_second_full_mock_scan_adds_no_http_requests(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "V2_STATE_DIR": directory,
            "TWELVEDATA_REQUEST_DELAY_SEC": "0",
            "PRE_SCAN_REFRESH_INTERVAL_SEC": "900",
            "MAX_DEEP_ANALYSIS_ASSETS": "8",
            "MAX_EXECUTION_QUOTE_ASSETS": "2",
        }):
            provider = TwelveDataV2Provider("key", cache_path=Path(directory) / "td.db")
            calls = []

            def http(request):
                calls.append(request.full_url)
                if "/quote?" in request.full_url:
                    return {"close": "100", "previous_close": "99", "bid": "99.99", "ask": "100.01"}
                return {"values": _trending_provider_rows()}

            provider._perform_http_request = http
            profiles = (SimpleNamespace(symbol="EUR/USD"),)
            with patch("market_analyst.app.list_asset_profiles", return_value=profiles):
                scan_once(provider=provider, articles=(), calendar=())
                first = len(calls)
                scan_once(provider=provider, articles=(), calendar=())
                second = len(calls)
        self.assertEqual(9, first)
        self.assertEqual(first, second)


def _provider_rows():
    return [
        {"datetime": "2026-08-12 01:00:00", "open": "10", "high": "11", "low": "9", "close": "10"},
        {"datetime": "2026-08-12 00:00:00", "open": "10", "high": "11", "low": "9", "close": "10"},
        {"datetime": "2026-08-11 23:00:00", "open": "10", "high": "11", "low": "9", "close": "10"},
    ]


def _trending_provider_rows():
    start = datetime(2026, 8, 12, 12, tzinfo=UTC)
    rows = []
    for index in range(62):
        close = 120 - index * .2
        rows.append({
            "datetime": (start - timedelta(hours=index)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": str(close - .05), "high": str(close + .1), "low": str(close - .1), "close": str(close),
        })
    return rows


def _rate_limit(retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return HTTPError("https://api.twelvedata.com", 429, "Too Many Requests", headers, None)


def _raise_or_return(value):
    if isinstance(value, Exception):
        raise value
    return value


if __name__ == "__main__":
    unittest.main()
