"""Production performance, sleep observability, and symbol cooldown regressions."""

from __future__ import annotations

import logging
import sqlite3
import sys
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from market_analyst.app import _sleep, scan_once
from market_analyst.cooldown import PersistentCooldown
from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import CandleSeries, MultiTimeframeData, TwelveDataUnavailable, TwelveDataV2Provider
from market_analyst.models import (
    Candle, ConfidenceBreakdown, Decision, MarketAnalysis, MarketRegime, Timeframe, TradeIdea,
)
from market_analyst.technical_evidence import analyze_technical
from market_analyst.yfinance_provider import (
    H1_FOR_H4_HISTORY, REQUIRED_HISTORY, YFINANCE_SYMBOLS, YFinanceProvider, _aggregate,
)


def test_prepare_scan_uses_sequential_bounded_batches_and_period_groups():
    symbols = [
        symbol for symbol, ticker in YFINANCE_SYMBOLS.items()
        if not ticker.startswith("^") and symbol not in {"DXY", "US10Y", "VIX"}
    ][:21]
    policy = {timeframe: 1 for timeframe in REQUIRED_HISTORY}
    calls = []
    active = 0
    maximum_active = 0

    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict("os.environ", {
        "YFINANCE_BATCH_SIZE": "10", "YFINANCE_MAX_WORKERS": "5",
    }):
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        provider.cached_candles = lambda *args, **kwargs: None

        def refresh(batch, timeframe, limit, *, period=None):
            nonlocal active, maximum_active
            active += 1
            maximum_active = max(maximum_active, active)
            calls.append((tuple(batch), timeframe, limit, period))
            active -= 1

        provider._refresh_batch = refresh
        provider.prepare_scan({symbol: policy for symbol in symbols})

    assert calls
    assert max(len(batch) for batch, *_ in calls) == 10
    assert all(len(batch) <= 10 for batch, *_ in calls)
    assert maximum_active == 1, "top-level batches must remain sequential"
    assert sum(timeframe == Timeframe.H1 for _, timeframe, _, _ in calls) == 3


def test_multi_ticker_worker_limit_and_single_ticker_fallback(monkeypatch):
    calls = []

    def download(tickers, **kwargs):
        calls.append((tickers, kwargs))
        return "frame"

    monkeypatch.setitem(sys.modules, "yfinance", SimpleNamespace(download=download))
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict("os.environ", {
        "YFINANCE_MAX_WORKERS": "5", "YFINANCE_HTTP_TIMEOUT_SEC": "7",
    }):
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        assert provider._download_batch(tuple(f"T{item}" for item in range(10)), "1h", "90d") == "frame"
        assert provider._download("EURUSD=X", "1h", "90d") == "frame"

    assert calls[0][1]["threads"] is False
    assert calls[0][1]["timeout"] == 7.0
    assert calls[1][1]["threads"] is False
    assert calls[1][1]["timeout"] == 7.0


def test_sdk_downloads_are_serialized_across_callers(monkeypatch):
    import concurrent.futures
    import threading
    active=maximum=0
    lock=threading.Lock()
    def download(tickers, **kwargs):
        nonlocal active,maximum
        assert kwargs['threads'] is False
        with lock:active+=1;maximum=max(maximum,active)
        try:time.sleep(.02);return 'frame'
        finally:
            with lock:active-=1
    configure=Mock()
    monkeypatch.setitem(sys.modules,'yfinance',SimpleNamespace(download=download,set_tz_cache_location=configure))
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        provider=YFinanceProvider(cache_path=Path(directory)/'yf.db')
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            result=list(pool.map(lambda _:provider._download_batch(('A','B'),'1h','90d'),range(4)))
        assert result==['frame']*4
    assert maximum==1
    configure.assert_called_once()
    assert 'forex-yfinance-' in configure.call_args.args[0]


def test_reduced_periods_h4_reuse_and_ema200_warmup():
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        assert provider._history_period("EUR/USD", Timeframe.WEEKLY, 260) == "6y"
        assert provider._history_period("EUR/USD", Timeframe.DAILY, 320) == "18mo"
        assert provider._history_period("EUR/USD", Timeframe.H1, 400) == "90d"
        assert provider._history_period("GER40", Timeframe.H1, 400) == "15mo"
        assert provider._history_period("EUR/USD", Timeframe.M15, 400) == "10d"
        assert provider._history_period("GER40", Timeframe.M15, 400) == "1mo"
        assert provider._history_period("EUR/USD", Timeframe.M5, 400) == "5d"
        assert provider._history_period("GER40", Timeframe.M5, 400) == "1mo"

        frame = _frame("1h", H1_FOR_H4_HISTORY)
        hourly = provider._normalize_frame(
            "EUR/USD", Timeframe.H1, frame, required_rows=H1_FOR_H4_HISTORY,
        )
        h4 = _aggregate(hourly, Timeframe.H4, 4)
        technical = analyze_technical(hourly[-REQUIRED_HISTORY[Timeframe.H1]:])

    assert len(hourly) == H1_FOR_H4_HISTORY
    assert len(h4) >= REQUIRED_HISTORY[Timeframe.H4]
    assert len(hourly[-REQUIRED_HISTORY[Timeframe.H1]:]) == 400
    assert technical.quality_score > 0


def test_large_and_reduced_network_histories_preserve_same_analysis_tail():
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        long = provider._normalize_frame("EUR/USD", Timeframe.H1, _shared_tail_frame("1h", 5000), required_rows=400)
        reduced = provider._normalize_frame("EUR/USD", Timeframe.H1, _shared_tail_frame("1h", 600), required_rows=400)
    assert long == reduced
    assert analyze_technical(long) == analyze_technical(reduced)


def test_sleep_reasons_and_twelvedata_timeout_are_observable(caplog):
    with caplog.at_level(logging.INFO):
        with patch("market_analyst.app.time.sleep") as scanner_sleep:
            _sleep("SCAN_INTERVAL", 300)
        with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict("os.environ", {
            "TWELVEDATA_REQUEST_DELAY_SEC": "0", "TWELVEDATA_HTTP_TIMEOUT_SEC": "8",
            "TWELVEDATA_MAX_RETRIES": "1", "TWELVEDATA_BACKOFF_BASE_SEC": "4",
        }):
            TwelveDataV2Provider.reset_global_state_for_tests()
            provider = TwelveDataV2Provider("mock", cache_path=Path(directory) / "td.db")
            TwelveDataV2Provider._next_request_at = time.monotonic() + 2
            with patch("market_analyst.market_data.time.sleep") as td_sleep:
                provider._wait_for_request_slot()
                outcomes = [_http_error(429), {"status": "ok"}]
                provider._perform_http_request = lambda request: _raise_or_return(outcomes.pop(0))
                assert provider._get("quote", {"symbol": "DXY"})["status"] == "ok"

    scanner_sleep.assert_called_once_with(300)
    assert provider.timeout == 8
    assert td_sleep.call_count >= 2
    messages = [record.message for record in caplog.records]
    assert any("reason=SCAN_INTERVAL" in message for message in messages)
    assert any("reason=TWELVEDATA_REQUEST_PACING" in message for message in messages)
    assert any("reason=TWELVEDATA_RETRY_BACKOFF" in message for message in messages)


@pytest.mark.parametrize("status", (400, 401, 403, 404))
def test_permanent_twelvedata_http_errors_are_never_retried(status):
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict("os.environ", {
        "TWELVEDATA_REQUEST_DELAY_SEC": "0", "TWELVEDATA_MAX_RETRIES": "3",
    }):
        TwelveDataV2Provider.reset_global_state_for_tests()
        provider = TwelveDataV2Provider("mock", cache_path=Path(directory) / "td.db")
        calls = []
        provider._perform_http_request = lambda request: calls.append(request) or _raise_or_return(_http_error(status))
        expected = TwelveDataUnavailable if status == 404 else HTTPError
        with pytest.raises(expected):
            provider._get("quote", {"symbol": "DXY"})
    assert len(calls) == 1


@pytest.mark.parametrize("first", ("BUY", "SELL"))
def test_symbol_cooldown_blocks_same_direction_but_allows_reversal_and_expires(first):
    start = datetime(2026, 8, 13, 12, tzinfo=UTC)
    opposite = "SELL" if first == "BUY" else "BUY"
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        path = Path(directory) / "state.db"
        PersistentCooldown(path, 60).mark_sent("XAU/USD", first, now=start)
        recreated = PersistentCooldown(path, 60)
        status = recreated.status("XAU/USD", first, now=start + timedelta(minutes=30))
        assert not recreated.allows("XAU/USD", first, now=start + timedelta(minutes=30))
        assert recreated.allows("XAU/USD", opposite, now=start + timedelta(minutes=30))
        assert status.last_direction == first
        assert status.remaining_seconds == 1800
        assert recreated.allows("EUR/USD", first, now=start + timedelta(minutes=30))
        assert recreated.allows("XAU/USD", first, now=start + timedelta(minutes=60))


def test_atomic_claim_blocks_duplicate_before_send_and_enforces_quota_window():
    start = datetime(2026, 9, 1, 1, tzinfo=UTC)
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        path = Path(directory) / "state.db"
        cooldown = PersistentCooldown(path, 60)

        first = cooldown.claim(
            "EUR/SEK", "BUY", now=start, minimum_minutes=180,
        )
        duplicate = PersistentCooldown(path, 60).claim(
            "EUR/SEK", "BUY", now=start + timedelta(minutes=5),
            minimum_minutes=180,
        )

        assert first.allowed
        assert not duplicate.allowed
        assert duplicate.remaining_seconds == 175 * 60
        assert not cooldown.status(
            "EUR/SEK", now=start + timedelta(minutes=179),
        ).allowed
        assert cooldown.status(
            "EUR/SEK", now=start + timedelta(minutes=180),
        ).allowed


def test_failed_delivery_can_release_exact_atomic_claim():
    start = datetime(2026, 9, 1, 1, tzinfo=UTC)
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        cooldown = PersistentCooldown(Path(directory) / "state.db", 60)
        assert cooldown.claim("EUR/SEK", "BUY", now=start).allowed

        assert not cooldown.release_claim(
            "EUR/SEK", "SELL", claimed_at=start,
        )
        assert not cooldown.status(
            "EUR/SEK", now=start + timedelta(minutes=1),
        ).allowed
        assert cooldown.release_claim(
            "EUR/SEK", "BUY", claimed_at=start,
        )
        assert cooldown.status(
            "EUR/SEK", now=start + timedelta(minutes=1),
        ).allowed


def test_scanner_reanalyzes_during_cooldown_but_persists_and_alerts_once(caplog):
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    analysis = MarketAnalysis(
        "XAU/USD", now, Decision.BUY, 82, MarketRegime.STRONG_TREND,
        ConfidenceBreakdown(80, 80, 80, 80, 80, 80), "test",
        trade_idea=TradeIdea(100, 101, 98, (103, 105), "test"),
    )
    candle = Candle(now - timedelta(minutes=10), 100, 101, 99, 100.5)
    snapshot = MultiTimeframeData("XAU/USD", {
        timeframe: CandleSeries("XAU/USD", timeframe, (candle,), "test", now)
        for timeframe in (Timeframe.M5, Timeframe.M15, Timeframe.H1)
    }, now)

    class Provider:
        def __init__(self):
            self.execution_calls = 0

        def execution_quality(self, snapshot, allow_http=True):
            self.execution_calls += int(allow_http)
            return ExecutionQuality(80, True, True)

    provider = Provider()
    profile = SimpleNamespace(symbol="XAU/USD", preferred_timeframes=(Timeframe.M5,), asset_class="commodity")
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict("os.environ", {
        "V2_STATE_DIR": directory, "V2_TELEGRAM_ENABLED": "false",
        "SYMBOL_SIGNAL_COOLDOWN_MINUTES": "60",
    }), patch("market_analyst.app.list_asset_profiles", return_value=(profile,)), \
         patch("market_analyst.app.build_provider_snapshot", return_value=snapshot), \
         patch("market_analyst.app.analyze_market", return_value=analysis) as analyzer, \
         patch("market_analyst.app._notify", return_value=True), \
         caplog.at_level(logging.INFO, logger="market_analyst"):
        first = scan_once(provider=provider, articles=(), calendar=(), observations=())
        second = scan_once(provider=provider, articles=(), calendar=(), observations=())
        with closing(sqlite3.connect(Path(directory) / "market_analyst.db")) as connection:
            persisted = connection.execute("SELECT COUNT(*) FROM analyses").fetchone()[0]

    assert first["BUY"] == second["BUY"] == 1
    assert first["COOLDOWN"] == 0 and second["COOLDOWN"] == 1
    assert analyzer.call_count == 4
    assert provider.execution_calls == 2
    assert persisted == 1
    assert any("action=BLOCK_TELEGRAM" in record.message for record in caplog.records)


def _frame(interval: str, count: int) -> pd.DataFrame:
    step = {"1h": timedelta(hours=1), "15m": timedelta(minutes=15), "5m": timedelta(minutes=5)}[interval]
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - step * 2
    index = pd.DatetimeIndex([end - step * (count - 1 - item) for item in range(count)])
    values = [100 + item * .001 for item in range(count)]
    return pd.DataFrame({
        "Open": values, "High": [value + .1 for value in values],
        "Low": [value - .1 for value in values], "Close": values,
        "Volume": [0] * count,
    }, index=index)


def _shared_tail_frame(interval: str, count: int) -> pd.DataFrame:
    frame = _frame(interval, count)
    values = [100 - (count - 1 - item) * .001 for item in range(count)]
    frame.loc[:, "Open"] = values
    frame.loc[:, "High"] = [value + .1 for value in values]
    frame.loc[:, "Low"] = [value - .1 for value in values]
    frame.loc[:, "Close"] = values
    return frame


def _http_error(status: int) -> HTTPError:
    return HTTPError("https://api.twelvedata.com/quote", status, "test", {}, None)


def _raise_or_return(value):
    if isinstance(value, Exception):
        raise value
    return value
