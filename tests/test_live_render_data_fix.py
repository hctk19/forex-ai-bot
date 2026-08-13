"""Real-world Yahoo sanitation and defensive analytics regression tests."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import threading
import time
import unittest

import pandas as pd

from market_analyst.analyst import analyze_market
from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import MarketDataUnavailable, TwelveDataV2Provider
from market_analyst.models import Decision, Timeframe
from market_analyst.multi_timeframe import TrendDirection, _analyze_timeframe
from market_analyst.runner import build_provider_snapshot
from market_analyst.technical_evidence import analyze_technical
from market_analyst.volatility import analyze_volatility
from market_analyst.yfinance_provider import YFinanceProvider, _sanitize_yahoo_row


class YahooSanitizationTests(unittest.TestCase):
    def test_minor_high_open_and_high_close_inconsistencies_are_repaired(self):
        high_open = _sanitize_yahoo_row(pd.Series({"Open": 100.0, "High": 99.99, "Low": 99.0, "Close": 99.5, "Volume": 0}))
        high_close = _sanitize_yahoo_row(pd.Series({"Open": 100.0, "High": 100.99, "Low": 99.0, "Close": 101.0, "Volume": 0}))
        self.assertEqual(100.0, high_open[1])
        self.assertEqual(101.0, high_close[1])
        self.assertTrue(high_open[-1] and high_close[-1])

    def test_minor_low_open_and_low_close_inconsistencies_are_repaired(self):
        low_open = _sanitize_yahoo_row(pd.Series({"Open": 100.0, "High": 101.0, "Low": 100.01, "Close": 100.5, "Volume": 0}))
        low_close = _sanitize_yahoo_row(pd.Series({"Open": 101.0, "High": 102.0, "Low": 100.01, "Close": 100.0, "Volume": 0}))
        self.assertEqual(100.0, low_open[2])
        self.assertEqual(100.0, low_close[2])
        self.assertTrue(low_open[-1] and low_close[-1])

    def test_nan_inf_negative_and_extreme_spike_rows_are_dropped(self):
        invalid = (
            {"Open": float("nan"), "High": 101, "Low": 99, "Close": 100},
            {"Open": 100, "High": float("inf"), "Low": 99, "Close": 100},
            {"Open": -100, "High": 101, "Low": 99, "Close": 100},
            {"Open": 100, "High": 1_000_000, "Low": 99, "Close": 100},
            {"Open": 100, "High": 80, "Low": 79, "Close": 100},
        )
        self.assertTrue(all(_sanitize_yahoo_row(pd.Series(row)) is None for row in invalid))

    def test_zero_fx_volume_is_accepted(self):
        result = _sanitize_yahoo_row(pd.Series({"Open": 100, "High": 101, "Low": 99, "Close": 100.5, "Volume": 0}))
        self.assertIsNotNone(result)
        self.assertEqual(0.0, result[4])

    def test_one_bad_row_does_not_kill_hundreds_of_valid_candles(self):
        with TemporaryDirectory() as directory:
            provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            frame = _frame("1h", 261, bad_index=100)
            candles = provider._normalize_frame("EUR/USD", Timeframe.H1, frame)
            stats = provider.sanitize_stats("EUR/USD", Timeframe.H1)
        self.assertEqual(260, len(candles))
        self.assertEqual((261, 0, 1, 260), (stats.raw_rows, stats.repaired, stats.dropped, stats.valid_rows))

    def test_invalid_timestamp_row_is_dropped_without_losing_valid_history(self):
        frame = _frame("1h", 3)
        frame.index = pd.DatetimeIndex((frame.index[0], pd.NaT, frame.index[2]))
        with TemporaryDirectory() as directory:
            provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            candles = provider._normalize_frame("EUR/USD", Timeframe.H1, frame)
            stats = provider.sanitize_stats("EUR/USD", Timeframe.H1)
        self.assertEqual(2, len(candles))
        self.assertEqual(1, stats.dropped)

    def test_repair_and_drop_are_summarized_per_dataset(self):
        frame = _frame("1h", 4)
        frame.iloc[0, frame.columns.get_loc("High")] = frame.iloc[0]["Open"] - .01
        frame.iloc[1, frame.columns.get_loc("Low")] = frame.iloc[1]["Open"] + .01
        frame.iloc[2, frame.columns.get_loc("Close")] = float("nan")
        with TemporaryDirectory() as directory:
            provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            with self.assertLogs("market_analyst.yfinance", level="WARNING") as captured:
                candles = provider._normalize_frame("GBP/JPY", Timeframe.H1, frame)
            stats = provider.sanitize_stats("GBP/JPY", Timeframe.H1)
        self.assertEqual(3, len(candles))
        self.assertEqual((2, 1, 3), (stats.repaired, stats.dropped, stats.valid_rows))
        self.assertEqual(1, sum("YF_SANITIZE" in line for line in captured.output))

    def test_insufficient_sanitized_history_is_safely_unavailable(self):
        with TemporaryDirectory() as directory:
            provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            provider._download = lambda *args: _frame("1h", 199)
            with self.assertRaises(MarketDataUnavailable):
                provider.get_completed_candles("EUR/USD", Timeframe.H1, 260)

    def test_production_provider_snapshot_and_analysis_survive_one_bad_row_per_download(self):
        with TemporaryDirectory() as directory:
            provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            provider._download = lambda ticker, interval, period: _frame(interval, 1100 if interval == "1h" else 300, bad_index=100)
            snapshot = build_provider_snapshot("EUR/USD", provider)
            analysis = analyze_market(
                snapshot, created_at=datetime.now(UTC), execution=ExecutionQuality(65, None, True),
            )
        self.assertIn(analysis.decision, set(Decision))


class NonFiniteAnalyticsDefenseTests(unittest.TestCase):
    def test_nan_never_reaches_trend_round_or_int(self):
        candles = tuple(SimpleNamespace(close=float("nan")) for _ in range(60))
        result = _analyze_timeframe(Timeframe.H1, candles)
        self.assertEqual(TrendDirection.INSUFFICIENT_DATA, result.direction)
        self.assertEqual(0, result.strength)

    def test_technical_and_volatility_use_safe_unknown_results(self):
        malformed = tuple(SimpleNamespace(open=100.0, high=101.0, low=99.0, close=float("inf")) for _ in range(200))
        technical = analyze_technical(malformed)
        volatility = analyze_volatility(malformed)
        self.assertEqual(0, technical.quality_score)
        self.assertEqual("unknown", volatility.state)
        self.assertTrue(volatility.data_anomaly)


class TwelveDataSerializedLimiterTests(unittest.TestCase):
    def setUp(self):
        TwelveDataV2Provider.reset_global_state_for_tests()

    def tearDown(self):
        TwelveDataV2Provider.reset_global_state_for_tests()

    def test_concurrent_calls_are_globally_serialized(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"TWELVEDATA_REQUEST_DELAY_SEC": "0"}):
            provider = TwelveDataV2Provider("test", cache_path=Path(directory) / "td.db")
            state = {"active": 0, "maximum": 0}
            state_lock = threading.Lock()

            def http(_request):
                with state_lock:
                    state["active"] += 1
                    state["maximum"] = max(state["maximum"], state["active"])
                time.sleep(.02)
                with state_lock:
                    state["active"] -= 1
                return {"status": "ok"}

            provider._perform_http_request = http
            errors = []
            threads = [threading.Thread(target=lambda symbol=symbol: _thread_get(provider, symbol, errors)) for symbol in ("DXY", "VIX", "US10Y")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual([], errors)
        self.assertEqual(1, state["maximum"])

    def test_retry_attempt_also_passes_global_request_limiter(self):
        from urllib.error import HTTPError
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "TWELVEDATA_REQUEST_DELAY_SEC": "0", "TWELVEDATA_MAX_RETRIES": "1", "TWELVEDATA_BACKOFF_BASE_SEC": "0",
        }):
            provider = TwelveDataV2Provider("test", cache_path=Path(directory) / "td.db")
            outcomes = [HTTPError("https://api.twelvedata.com", 429, "rate", {}, None), {"status": "ok"}]
            provider._perform_http_request = lambda _request: _raise_or_return(outcomes.pop(0))
            provider._wait_for_request_slot = MagicMock()
            with patch("market_analyst.market_data.time.sleep"):
                provider._get("quote", {"symbol": "DXY"})
        self.assertEqual(2, provider._wait_for_request_slot.call_count)


def _thread_get(provider, symbol, errors):
    try:
        provider._get("quote", {"symbol": symbol})
    except Exception as exc:  # pragma: no cover - asserted through errors
        errors.append(exc)


def _raise_or_return(value):
    if isinstance(value, Exception):
        raise value
    return value


def _frame(interval, count, bad_index=None):
    step = {"1wk": timedelta(days=7), "1d": timedelta(days=1), "1h": timedelta(hours=1), "15m": timedelta(minutes=15), "5m": timedelta(minutes=5)}[interval]
    now = datetime.now(UTC)
    end_lag = {"1wk": timedelta(days=14), "1d": timedelta(days=2), "1h": timedelta(hours=2), "15m": timedelta(minutes=30), "5m": timedelta(minutes=10)}[interval]
    end = now - end_lag
    index = pd.DatetimeIndex([end - step * (count - 1 - item) for item in range(count)])
    values = [100 + item * .01 for item in range(count)]
    frame = pd.DataFrame({
        "Open": values, "High": [value + .1 for value in values], "Low": [value - .1 for value in values],
        "Close": [value + .02 for value in values], "Volume": [0] * count,
    }, index=index)
    if bad_index is not None:
        frame.iloc[bad_index, frame.columns.get_loc("High")] = float("nan")
    return frame


if __name__ == "__main__":
    unittest.main()
