"""Production logging cleanup and commodity weekly fallback tests."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse

import pandas as pd
import pytest

from market_analyst.app import _log_market_data_summary
from market_analyst.market_data import MarketDataUnavailable, TwelveDataUnavailable, TwelveDataV2Provider, _resample_completed_weeks
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import TWELVEDATA_INSTRUMENTS, TWELVEDATA_SYMBOLS
from market_analyst.yfinance_provider import YFinanceProvider


def test_normal_yfinance_cleaning_and_market_missing_emit_no_warning(caplog):
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        frame = _yf_frame(300)
        frame.iloc[:30, :] = float("nan")
        frame.iloc[40, frame.columns.get_loc("High")] = frame.iloc[40]["Open"] - .01
        with caplog.at_level("DEBUG", logger="market_analyst.yfinance"):
            candles = provider._normalize_frame("EUR/USD", Timeframe.H1, frame, required_rows=260)
        stats = provider.sanitize_stats("EUR/USD", Timeframe.H1)
    assert len(candles) == 260
    assert stats.market_missing_rows == 30
    assert stats.invalid_dropped == 0
    assert stats.repaired == 1
    assert not [record for record in caplog.records if record.levelname in {"WARNING", "ERROR"}]
    messages = [record.message for record in caplog.records if "YF_SANITIZE" in record.message]
    assert len(messages) == 1
    assert "valid_retained=" in messages[0]
    assert "dropped=" not in messages[0].replace("invalid_dropped=", "")


def test_excessive_invalid_ratio_can_emit_warning(caplog):
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        frame = _yf_frame(300)
        frame.iloc[:30, frame.columns.get_loc("Close")] = float("inf")
        with caplog.at_level("WARNING", logger="market_analyst.yfinance"):
            provider._normalize_frame("EUR/USD", Timeframe.H1, frame, required_rows=260)
    warnings = [record.message for record in caplog.records if record.levelname == "WARNING"]
    assert len(warnings) == 1
    assert "invalid_dropped=30" in warnings[0]


def test_weekly_minor_invalid_row_with_large_usable_history_is_not_warning(caplog):
    count = 523
    end = datetime.now(UTC) - timedelta(days=2)
    index = pd.DatetimeIndex([end - timedelta(weeks=count - 1 - item) for item in range(count)])
    values = [100 + item * .01 for item in range(count)]
    frame = pd.DataFrame({
        "Open": values, "High": [item + .1 for item in values],
        "Low": [item - .1 for item in values], "Close": values,
        "Volume": [0] * count,
    }, index=index)
    frame.iloc[100, frame.columns.get_loc("Close")] = float("inf")

    with TemporaryDirectory(dir=Path.cwd()) as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        with caplog.at_level("DEBUG", logger="market_analyst.yfinance"):
            candles = provider._normalize_frame(
                "EUR/USD", Timeframe.WEEKLY, frame, required_rows=260,
            )
        stats = provider.sanitize_stats("EUR/USD", Timeframe.WEEKLY)

    assert len(candles) == 260
    assert stats.raw_rows == 523
    assert stats.valid_before_tail == 521
    assert stats.valid_rows == 260
    assert stats.invalid_dropped == 1
    assert not [record for record in caplog.records if record.levelno >= 30]
    message = next(record.message for record in caplog.records if "YF_SANITIZE" in record.message)
    assert "valid_before_tail=521" in message
    assert "valid_retained=260" in message


def test_yfinance_scan_emits_one_aggregate_info_log(caplog):
    metrics = {
        "http_requests": 0, "cache_hits": 0, "cache_misses": 0, "429_count": 0,
        "yfinance_downloads": 6, "yfinance_raw_rows": 1000,
        "yfinance_market_missing_removed": 100, "yfinance_repaired": 3,
        "yfinance_invalid_dropped": 2, "yfinance_rows_cached": 900,
        "yfinance_max_rows_per_analyzer_series": 400, "yfinance_cold_start_seconds": 1.25,
    }
    provider = SimpleNamespace(
        scan_metrics=lambda: metrics,
        budget_snapshot=lambda: SimpleNamespace(
            used_operational=0, operational_budget=650, operational_remaining=650,
            used_today=0, remaining_today=800,
        ),
    )
    with caplog.at_level("INFO", logger="market_analyst"):
        _log_market_data_summary(provider)
    logs = [record.message for record in caplog.records if record.message.startswith("YF_BATCH")]
    assert len(logs) == 1
    assert "max_rows_to_analyzer=400" in logs[0]


@pytest.mark.parametrize("internal,api_symbol", (
    ("BRENT", "XBR/USD"), ("PLATINUM", "XPT/USD"), ("PALLADIUM", "XPD/USD"),
))
def test_commodity_weekly_uses_daily_fallback(internal, api_symbol):
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        TwelveDataV2Provider.reset_global_state_for_tests()
        with patch.dict("os.environ", {"TWELVEDATA_REQUEST_DELAY_SEC": "0"}):
            provider = TwelveDataV2Provider("mock", cache_path=Path(directory) / f"{internal}.db")
        calls = []

        def http(request):
            query = parse_qs(urlparse(request.full_url).query)
            calls.append((query["symbol"][0], query["interval"][0]))
            return {"values": _daily_rows(2200)}

        provider._perform_http_request = http
        candles = provider.get_completed_candles(api_symbol, Timeframe.WEEKLY, 260)
    assert len(candles) == 260
    assert calls == [(api_symbol, "1day")]
    assert TWELVEDATA_SYMBOLS[internal] == api_symbol
    assert TWELVEDATA_INSTRUMENTS[internal].weekly_source == "daily_resampled"


def test_copper_uses_validated_hg1_native_symbol():
    assert TWELVEDATA_SYMBOLS["COPPER"] == "HG1"
    assert TWELVEDATA_INSTRUMENTS["COPPER"].weekly_source == "native"
    assert "XCU/USD" not in TWELVEDATA_SYMBOLS.values()


def test_xag_exact_requests_use_daily_weekly_fallback_and_native_lower_timeframes():
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        TwelveDataV2Provider.reset_global_state_for_tests()
        with patch.dict("os.environ", {"TWELVEDATA_REQUEST_DELAY_SEC": "0"}):
            provider = TwelveDataV2Provider("mock", cache_path=Path(directory) / "xag.db")
        calls = []

        def http(request):
            query = parse_qs(urlparse(request.full_url).query)
            symbol, interval = query["symbol"][0], query["interval"][0]
            outputsize = int(query["outputsize"][0])
            calls.append((symbol, interval, outputsize))
            return {"values": _interval_rows(outputsize, interval)}

        provider._perform_http_request = http
        for timeframe in (
            Timeframe.WEEKLY, Timeframe.DAILY, Timeframe.H4,
            Timeframe.H1, Timeframe.M15, Timeframe.M5,
        ):
            candles = provider.get_completed_candles("XAG/USD", timeframe, 2)
            assert len(candles) == 2

    assert TWELVEDATA_SYMBOLS["XAG/USD"] == "XAG/USD"
    assert TWELVEDATA_INSTRUMENTS["XAG/USD"].weekly_source == "daily_resampled"
    assert calls == [
        ("XAG/USD", "1day", 31),
        ("XAG/USD", "1day", 3),
        ("XAG/USD", "4h", 3),
        ("XAG/USD", "1h", 3),
        ("XAG/USD", "15min", 3),
        ("XAG/USD", "5min", 3),
    ]


def test_natgas_absence_is_controlled_before_twelvedata_http():
    class NeverCalledProvider:
        def __init__(self):
            self.calls = 0

        def get_completed_candles(self, *args, **kwargs):
            self.calls += 1
            raise AssertionError("HTTP provider must not be called for an unlisted symbol")

    from market_analyst.provider_router import HybridMarketDataProvider

    twelve_data = NeverCalledProvider()
    router = HybridMarketDataProvider(twelve_data=twelve_data, yfinance=object())
    with pytest.raises(MarketDataUnavailable, match="validated_catalog=/commodities"):
        router.get_completed_candles("NATGAS", Timeframe.H1, 260)
    assert twelve_data.calls == 0
    assert "NATGAS" not in TWELVEDATA_SYMBOLS
    assert TWELVEDATA_INSTRUMENTS["NATGAS"].catalogue_status == "not_listed"


def test_weekly_resample_ohlc_and_current_week_exclusion():
    now = datetime(2026, 8, 13, 12, tzinfo=UTC)  # Thursday
    prior_monday = datetime(2026, 8, 3, tzinfo=UTC)
    current_monday = datetime(2026, 8, 10, tzinfo=UTC)
    daily = tuple(
        Candle(prior_monday + timedelta(days=index), 100 + index, 105 + index, 95 - index, 101 + index, index)
        for index in range(5)
    ) + (
        Candle(current_monday, 999, 1000, 998, 999, 1),
    )
    weekly = _resample_completed_weeks(daily, now)
    assert len(weekly) == 1
    assert weekly[0].timestamp == prior_monday
    assert (weekly[0].open, weekly[0].high, weekly[0].low, weekly[0].close) == (100, 109, 91, 105)
    assert weekly[0].volume == 10


def test_twelvedata_http_404_is_controlled_provider_error():
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        TwelveDataV2Provider.reset_global_state_for_tests()
        with patch.dict("os.environ", {"TWELVEDATA_REQUEST_DELAY_SEC": "0"}):
            provider = TwelveDataV2Provider("mock", cache_path=Path(directory) / "404.db")
        provider._perform_http_request = lambda _request: (_ for _ in ()).throw(
            HTTPError("https://api.twelvedata.com/time_series", 404, "not found", {}, None)
        )
        with pytest.raises(TwelveDataUnavailable, match="TWELVEDATA_SYMBOL_NOT_FOUND_OR_INTERVAL_UNSUPPORTED"):
            provider.get_completed_candles("UNKNOWN", Timeframe.H1, 2)


def _yf_frame(count):
    end = datetime.now(UTC) - timedelta(hours=2)
    index = pd.DatetimeIndex([end - timedelta(hours=count - 1 - item) for item in range(count)])
    values = [100 + item * .01 for item in range(count)]
    return pd.DataFrame({
        "Open": values, "High": [item + .1 for item in values],
        "Low": [item - .1 for item in values], "Close": [item + .02 for item in values],
        "Volume": [0] * count,
    }, index=index)


def _daily_rows(count):
    start = datetime.now(UTC).date() - timedelta(days=count)
    values = []
    for index in reversed(range(count)):
        day = start + timedelta(days=index)
        price = 100 + index * .01
        values.append({
            "datetime": day.isoformat(), "open": str(price), "high": str(price + 1),
            "low": str(price - 1), "close": str(price + .5), "volume": "0",
        })
    return values


def _interval_rows(count, interval):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    step = {
        "1day": timedelta(days=1), "4h": timedelta(hours=4),
        "1h": timedelta(hours=1), "15min": timedelta(minutes=15),
        "5min": timedelta(minutes=5),
    }[interval]
    return [
        {
            "datetime": (now - step * index).strftime("%Y-%m-%d %H:%M:%S"),
            "open": str(100 + index), "high": str(101 + index),
            "low": str(99 + index), "close": str(100.5 + index), "volume": "0",
        }
        for index in range(count)
    ]
