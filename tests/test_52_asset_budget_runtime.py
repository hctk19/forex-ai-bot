"""Production-path validation of the active-universe TwelveData budget."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch
from contextlib import ExitStack
import sys
import unittest

import pandas as pd

from market_analyst.app import _refresh_policy, scan_once
from market_analyst.assets import list_asset_profiles
from market_analyst.market_data import TwelveDataV2Provider
from market_analyst.provider_router import HybridMarketDataProvider, TWELVEDATA_ASSETS, TWELVEDATA_SYMBOLS
from market_analyst.runner import build_provider_snapshot
from market_analyst.yfinance_provider import YFinanceProvider


class MutableDateTime(datetime):
    current = datetime(2026, 8, 10, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        value = cls.current
        return value.astimezone(tz) if tz else value.replace(tzinfo=None)


class CacheClockType(type):
    def __instancecheck__(cls, value):
        return isinstance(value, datetime)


class CacheDateTime(MutableDateTime, metaclass=CacheClockType):
    current = datetime(2026, 11, 24, 14, 32, tzinfo=UTC)


class FullUniverseColdStartTests(unittest.TestCase):
    def test_real_48_asset_cold_start_and_second_scan_cache_reuse(self):
        with TemporaryDirectory() as directory, ExitStack() as clocks, patch.dict("os.environ", {
            "V2_STATE_DIR": directory, "TWELVEDATA_REQUEST_DELAY_SEC": "0",
            "COMMODITY_TWELVEDATA_ENABLED": "true",
            "OPENAI_API_KEY": "", "V2_TELEGRAM_ENABLED": "false",
        }):
            # Cache reuse must not depend on the runner crossing an actual M5,
            # H1, H4 or UTC-day boundary while this offline test executes.
            for name, module in tuple(sys.modules.items()):
                if name.startswith("market_analyst.") and getattr(module,"datetime",None) is datetime:
                    clocks.enter_context(patch.object(module,"datetime",CacheDateTime))
            twelve = TwelveDataV2Provider("mock", cache_path=Path(directory) / "td.db")
            yahoo = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            td_calls, yf_calls = [], []
            twelve._perform_http_request = lambda request: _td_response(request, td_calls, CacheDateTime.now(UTC))
            yahoo._download = lambda ticker, interval, period: _yf_response(ticker, interval, period, yf_calls, CacheDateTime.now(UTC))
            yahoo._download_batch = lambda tickers, interval, period: _yf_batch_response(tickers, interval, period, yf_calls, CacheDateTime.now(UTC))
            router = HybridMarketDataProvider(twelve, yahoo)

            first_counts = scan_once(provider=router, articles=(), calendar=())
            first_td, first_yf = len(td_calls), len(yf_calls)
            second_counts = scan_once(provider=router, articles=(), calendar=())

        profiles = list_asset_profiles()
        self.assertEqual(48, len(profiles))
        self.assertEqual(4, sum(router.provider_name(item.symbol) == "twelvedata" for item in profiles))
        self.assertEqual(44, sum(router.provider_name(item.symbol) == "yfinance" for item in profiles))
        # WTI and BRENT now include their required M5 profile series.
        self.assertEqual(24, first_td)
        self.assertEqual(34, first_yf)
        self.assertEqual(0, len(td_calls) - first_td)
        # Both scans share one explicit UTC clock: the second is a pure cache hit.
        self.assertEqual(0, len(yf_calls) - first_yf)
        for counts in (first_counts, second_counts):
            evaluated = sum(counts[key] for key in ("BUY", "SELL", "WAIT", "NO_TRADE", "DATA_UNAVAILABLE"))
            self.assertEqual(48, evaluated)
            self.assertEqual(0, counts["ERROR"])


class TwentyFourHourProductionCacheSimulationTests(unittest.TestCase):
    def test_worst_case_quote_and_timeframe_refresh_stays_below_650(self):
        counters = {"1week": 0, "1day": 0, "4h": 0, "1h": 0, "15min": 0, "5min": 0, "quote": 0}
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "V2_STATE_DIR": directory, "TWELVEDATA_REQUEST_DELAY_SEC": "0",
            "TWELVEDATA_DAILY_LIMIT": "800", "TWELVEDATA_DAILY_BUDGET": "650",
            "COMMODITY_TWELVEDATA_ENABLED": "true",
            "TWELVEDATA_QUOTE_CACHE_SEC": "3600",
        }), patch("market_analyst.market_data.datetime", MutableDateTime):
            TwelveDataV2Provider.reset_global_state_for_tests()
            twelve = TwelveDataV2Provider("mock", cache_path=Path(directory) / "td.db")
            yahoo = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            router = HybridMarketDataProvider(twelve, yahoo)
            profiles = [item for item in list_asset_profiles() if item.symbol in TWELVEDATA_SYMBOLS]
            # Use an in-memory candle/quote cache for the virtual clock. The
            # real RequestBudget remains SQLite-backed, so every simulated HTTP
            # call still consumes and verifies the production daily budget.
            candle_cache = {}
            quote_cache = {}

            def read_cache(key, *, minimum_refresh_seconds=None, allow_stale=False):
                row = candle_cache.get(key)
                if row is None:
                    twelve._metrics["cache_misses"] += 1
                    return None
                fetched_at, expires_at, candles = row
                now = MutableDateTime.current
                usable = (
                    allow_stale or expires_at > now or
                    minimum_refresh_seconds is not None and
                    now - fetched_at < timedelta(seconds=minimum_refresh_seconds)
                )
                if not usable:
                    twelve._metrics["cache_misses"] += 1
                    return None
                twelve._metrics["cache_hits"] += 1
                return candles

            def write_cache(key, candles):
                now = MutableDateTime.current
                candle_cache[key] = (now, twelve._cache_expiry(key[1], now), candles)

            def cached_quote(symbol, *, purpose, allow_http=True):
                now = MutableDateTime.current
                row = quote_cache.get((symbol, purpose))
                if row and row[0] > now:
                    twelve._metrics["cache_hits"] += 1
                    return row[1]
                twelve._metrics["cache_misses"] += 1
                if not allow_http:
                    raise RuntimeError("quote cache miss")
                payload = twelve._get("quote", {"symbol": symbol, "apikey": twelve.api_key})
                quote_cache[(symbol, purpose)] = (now + timedelta(hours=1), payload)
                return payload

            twelve._read_cache = read_cache
            twelve._write_cache = write_cache
            twelve._cached_quote = cached_quote

            def http(request):
                query = parse_qs(urlparse(request.full_url).query)
                if "/quote?" in request.full_url:
                    counters["quote"] += 1
                    return {"close": "100", "previous_close": "99", "bid": "99.99", "ask": "100.01"}
                interval = query["interval"][0]
                counters[interval] += 1
                outputsize = int(query.get("outputsize", ["261"])[0])
                return {"values": _td_rows(MutableDateTime.current, outputsize, interval)}

            twelve._perform_http_request = http
            start = datetime(2026, 8, 10, tzinfo=UTC)
            for scan_index in range(24 * 60 // 5):
                MutableDateTime.current = start + timedelta(minutes=scan_index * 5)
                for profile in profiles:
                    snapshot = build_provider_snapshot(
                        profile.symbol, router, timeframes=profile.preferred_timeframes,
                        refresh_seconds=_refresh_policy(profile, router, MutableDateTime.current),
                    )
                    # Deliberate worst case: every commodity is assumed to be a
                    # final-signal candidate. Production quote cache still applies.
                    router.execution_quality(snapshot, allow_http=True)

            budget = twelve.budget_snapshot()

        total = sum(counters.values())
        self.assertEqual(2, counters["1week"])
        self.assertEqual(6, counters["1day"])
        self.assertEqual(8, counters["4h"])
        self.assertEqual(20, counters["1h"])
        self.assertEqual(40, counters["15min"])
        # Includes the newly required WTI/BRENT M5 profile refreshes.
        self.assertEqual(198, counters["5min"])
        self.assertEqual(96, counters["quote"])
        self.assertLess(counters["5min"], 8 * 24 * 60 // 5)
        self.assertLess(total, 650)
        self.assertEqual(total, budget.used_operational)
        self.assertLessEqual(budget.used_today, 800)


def _td_response(request, calls, now):
    calls.append(request.full_url)
    if "/quote?" in request.full_url:
        return {"close": "100", "previous_close": "99", "bid": "99.99", "ask": "100.01"}
    query = parse_qs(urlparse(request.full_url).query)
    outputsize = int(query.get("outputsize", ["261"])[0])
    interval = query["interval"][0]
    return {"values": _td_rows(now, outputsize, interval)}


def _td_rows(now, count, interval="1h"):
    step = {
        "1week": timedelta(days=7), "1day": timedelta(days=1), "4h": timedelta(hours=4),
        "1h": timedelta(hours=1), "15min": timedelta(minutes=15), "5min": timedelta(minutes=5),
    }[interval]
    return [
        {"datetime": (now - step * index).strftime("%Y-%m-%d %H:%M:%S"),
         "open": str(100 + index * .05), "high": str(101 + index * .05),
         "low": str(99 + index * .05), "close": str(100.5 + index * .05)}
        for index in range(count)
    ]


def _yf_response(ticker, interval, period, calls, now):
    calls.append((ticker, interval))
    step = {"1wk": timedelta(days=7), "1d": timedelta(days=1), "1h": timedelta(hours=1), "15m": timedelta(minutes=15), "5m": timedelta(minutes=5)}[interval]
    count = 1100 if interval == "1h" else 300
    index = pd.DatetimeIndex([now - step * (count - item) for item in range(count)])
    values = [100 + item * .02 for item in range(count)]
    return pd.DataFrame({"Open": [item - .01 for item in values], "High": [item + .05 for item in values], "Low": [item - .05 for item in values], "Close": values, "Volume": [100] * count}, index=index)


def _yf_batch_response(tickers, interval, period, calls, now):
    calls.append((tuple(tickers), interval))
    step = {"1wk": timedelta(days=7), "1d": timedelta(days=1), "1h": timedelta(hours=1), "15m": timedelta(minutes=15), "5m": timedelta(minutes=5)}[interval]
    count = 1100 if interval == "1h" else 300
    index = pd.DatetimeIndex([now - step * (count - item) for item in range(count)])
    fields = {}
    for ticker in tickers:
        values = [100 + item * .02 for item in range(count)]
        fields[("Open", ticker)] = [item - .01 for item in values]
        fields[("High", ticker)] = [item + .05 for item in values]
        fields[("Low", ticker)] = [item - .05 for item in values]
        fields[("Close", ticker)] = values
        fields[("Volume", ticker)] = [100] * count
    return pd.DataFrame(fields, index=index)
