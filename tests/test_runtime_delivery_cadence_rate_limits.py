"""Focused regressions for delivery, cadence, and provider rate limits."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import Mock, patch

import pandas as pd
import pytest

import telegram_engine
from market_analyst.app import _log_telegram_status, _next_scan_wait, main, scan_once
from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import (
    CandleSeries, MultiTimeframeData, TwelveDataRateLimited, TwelveDataV2Provider,
)
from market_analyst.models import (
    Candle, ConfidenceBreakdown, Decision, MarketAnalysis, MarketRegime, Timeframe, TradeIdea,
)
from market_analyst.yfinance_provider import YFinanceProvider


class _Response:
    def __init__(self, status: int, payload: object):
        self.status = status
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


@pytest.fixture
def telegram_environment():
    with patch.dict(os.environ, {
        "V2_TELEGRAM_ENABLED": "true",
        "TG_BOT_TOKEN": "secret-token-value",
        "TG_CHAT_ID": "secret-chat-value",
    }):
        yield


def test_telegram_success_requires_http_200_and_ok_true(telegram_environment):
    with patch("telegram_engine.urlopen", return_value=_Response(200, {"ok": True})):
        assert telegram_engine.send_telegram("test") is True


@pytest.mark.parametrize("response", [
    _Response(200, {"ok": False}),
    _Response(503, {"ok": True}),
])
def test_telegram_api_or_http_failure_returns_false(telegram_environment, response):
    with patch("telegram_engine.urlopen", return_value=response):
        assert telegram_engine.send_telegram("test") is False


def test_telegram_timeout_and_disabled_return_false(telegram_environment):
    with patch("telegram_engine.urlopen", side_effect=TimeoutError):
        assert telegram_engine.send_telegram("test") is False
    with patch.dict(os.environ, {"V2_TELEGRAM_ENABLED": "false"}), \
         patch("telegram_engine.urlopen") as http:
        assert telegram_engine.send_telegram("test") is False
        http.assert_not_called()


@pytest.mark.parametrize(("token", "chat_id"), [("", "chat"), ("token", "")])
def test_telegram_missing_credentials_return_false(token, chat_id):
    with patch.dict(os.environ, {
        "V2_TELEGRAM_ENABLED": "true", "TG_BOT_TOKEN": token, "TG_CHAT_ID": chat_id,
    }), patch("telegram_engine.urlopen") as http:
        assert telegram_engine.send_telegram("test") is False
        http.assert_not_called()


def test_telegram_logs_never_expose_secrets(telegram_environment, caplog):
    with caplog.at_level(logging.INFO), \
         patch("telegram_engine.urlopen", return_value=_Response(500, {"ok": False})):
        assert telegram_engine.send_telegram("test") is False
        _log_telegram_status()
    output = "\n".join(record.getMessage() for record in caplog.records)
    assert "secret-token-value" not in output
    assert "secret-chat-value" not in output
    assert "token_present=true" in output
    assert "chat_id_present=true" in output


@pytest.mark.parametrize(("elapsed", "expected"), [(82, 218), (300, 0), (400, 0)])
def test_true_start_to_start_cadence_wait(elapsed, expected):
    assert _next_scan_wait(300, elapsed) == expected


def test_main_waits_after_completed_scan_without_overlap():
    events = []

    def run_scan(*, provider):
        events.append("scan")

    def stop_after_sleep(reason, seconds):
        events.append((reason, seconds))
        raise RuntimeError("stop after first cycle")

    provider = Mock()
    with patch("market_analyst.app.quiet_seconds", return_value=0), patch.dict(os.environ, {"RUN_ONCE": "false", "SCAN_INTERVAL_SEC": "300"}), \
         patch("market_analyst.app.HybridMarketDataProvider", return_value=provider), \
         patch("market_analyst.app._log_telegram_status"), \
         patch("market_analyst.app.scan_once", side_effect=run_scan), \
         patch("market_analyst.app.time.monotonic", side_effect=(100.0, 182.0)), \
         patch("market_analyst.app._sleep", side_effect=stop_after_sleep):
        with pytest.raises(RuntimeError, match="stop after first cycle"):
            main()
    provider.startup.assert_called_once_with()
    assert events == ["scan", ("SCAN_INTERVAL", 218.0)]


@pytest.mark.parametrize(("delivered", "second_cooldown", "notify_calls", "saved"), [
    (True, 1, 1, 1),
    (False, 0, 2, 2),
])
def test_signal_cooldown_starts_only_after_confirmed_delivery(
    delivered, second_cooldown, notify_calls, saved,
):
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
        def execution_quality(self, snapshot, allow_http=True):
            return ExecutionQuality(80, True, True)

    profile = SimpleNamespace(
        symbol="XAU/USD", preferred_timeframes=(Timeframe.M5,), asset_class="commodity",
    )
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "V2_STATE_DIR": directory, "SYMBOL_SIGNAL_COOLDOWN_MINUTES": "60",
    }), patch("market_analyst.app.list_asset_profiles", return_value=(profile,)), \
         patch("market_analyst.app.build_provider_snapshot", return_value=snapshot), \
         patch("market_analyst.app.analyze_market", return_value=analysis), \
         patch("market_analyst.app._notify", return_value=delivered) as notify:
        first = scan_once(provider=Provider(), articles=(), calendar=(), observations=())
        second = scan_once(provider=Provider(), articles=(), calendar=(), observations=())
        with closing(sqlite3.connect(Path(directory) / "market_analyst.db")) as connection:
            saved_rows = connection.execute("SELECT COUNT(*) FROM analyses").fetchone()[0]
    assert first["COOLDOWN"] == 0
    assert second["COOLDOWN"] == second_cooldown
    assert notify.call_count == notify_calls
    assert saved_rows == saved


def test_yahoo_rate_limited_symbol_opens_global_circuit_and_healthy_batch_data_survives():
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "YFINANCE_MAX_RETRIES": "1", "YFINANCE_RETRY_BACKOFF_SEC": "0",
    }):
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        healthy = _daily_frame()

        def batch(_tickers, _interval, _period):
            provider._last_batch_failures = {
                "AUDNZD=X": "YFRateLimitError: Too Many Requests",
            }
            return pd.concat({"EURUSD=X": healthy}, axis=1)

        retries = []
        provider._download_batch = batch
        provider._download = lambda ticker, interval, period: retries.append(ticker) or _daily_frame()
        provider._refresh_batch(("EUR/USD", "AUD/NZD"), Timeframe.DAILY, 2, period="5d")

        assert len(provider.cached_candles("EUR/USD", Timeframe.DAILY, 2)) == 2
        assert provider.cached_candles("AUD/NZD", Timeframe.DAILY, 2) is None
        assert retries == []
        assert provider._rate_limit_reason == "RATE_LIMITED"


def test_yahoo_rate_limit_circuit_prevents_single_retry_and_uses_cached_context(caplog):
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "YFINANCE_MAX_RETRIES": "1", "YFINANCE_RETRY_BACKOFF_SEC": "0",
    }):
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        cached = tuple(
            Candle(datetime.now(UTC) - timedelta(days=offset + 10), 100, 101, 99, 100)
            for offset in reversed(range(2))
        )
        provider._write_cache("AUD/NZD", Timeframe.DAILY, 2, cached)

        def batch(_tickers, _interval, _period):
            provider._last_batch_failures = {
                "AUDNZD=X": "YFRateLimitError: Too Many Requests",
            }
            return pd.DataFrame()

        retries = []
        provider._download_batch = batch

        def failed_retry(ticker, _interval, _period):
            retries.append(ticker)
            raise RuntimeError("YFRateLimitError: Too Many Requests")

        provider._download = failed_retry
        with caplog.at_level(logging.INFO, logger="market_analyst.yfinance"):
            provider._refresh_batch(("AUD/NZD",), Timeframe.DAILY, 2, period="5d")
            retained = provider.get_completed_candles("AUD/NZD", Timeframe.DAILY, 2)
        assert retries == []
        assert retained == cached
        assert any("YF_CIRCUIT_OPEN" in record.getMessage() for record in caplog.records)
        assert any("YF_CACHE_FALLBACK" in record.getMessage() for record in caplog.records)


def test_yahoo_safe_concurrency_defaults(monkeypatch):
    monkeypatch.delenv("YFINANCE_BATCH_SIZE", raising=False)
    monkeypatch.delenv("YFINANCE_MAX_WORKERS", raising=False)
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        metrics = YFinanceProvider(cache_path=Path(directory) / "yf.db").scan_metrics()
    assert metrics["batch_size"] == 8
    assert metrics["max_workers"] == 1


def test_twelvedata_429_attempts_are_bounded_counted_and_stop_other_assets():
    TwelveDataV2Provider.reset_global_state_for_tests()
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "TWELVEDATA_REQUEST_DELAY_SEC": "0", "TWELVEDATA_MAX_RETRIES": "3",
        "TWELVEDATA_429_MAX_RETRIES": "1", "TWELVEDATA_BACKOFF_BASE_SEC": "0",
        "TWELVEDATA_PROVIDER_COOLDOWN_SEC": "60",
    }):
        provider = TwelveDataV2Provider("key", cache_path=Path(directory) / "td.db")
        calls = []

        def rate_limited(_request):
            calls.append("http")
            raise HTTPError("https://api.twelvedata.com", 429, "rate", {}, None)

        provider._perform_http_request = rate_limited
        with patch("market_analyst.market_data.time.sleep"):
            with pytest.raises(TwelveDataRateLimited):
                provider._get("time_series", {"symbol": "XAU/USD", "interval": "5min"})
        with pytest.raises(TwelveDataRateLimited):
            provider._get("time_series", {"symbol": "WTI", "interval": "5min"})
        budget = provider.budget_snapshot()
    TwelveDataV2Provider.reset_global_state_for_tests()
    assert len(calls) == 2
    assert budget.used_today == 2
    assert budget.used_operational == 1
    assert budget.used_reserved == 1


def test_twelvedata_fresh_cache_is_used_during_provider_cooldown(caplog):
    TwelveDataV2Provider.reset_global_state_for_tests()
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "TWELVEDATA_REQUEST_DELAY_SEC": "0",
    }):
        provider = TwelveDataV2Provider("key", cache_path=Path(directory) / "td.db")
        calls = []
        provider._perform_http_request = lambda request: calls.append(request) or {"values": _td_rows()}
        provider.get_completed_candles("XAU/USD", Timeframe.H1, 2)
        provider._set_global_cooldown(60)
        with caplog.at_level(logging.INFO, logger="market_analyst.twelvedata"):
            cached = provider.get_completed_candles("XAU/USD", Timeframe.H1, 2)
    TwelveDataV2Provider.reset_global_state_for_tests()
    assert len(cached) == 2
    assert len(calls) == 1
    assert any("TD_CACHE_FALLBACK" in record.getMessage() for record in caplog.records)


def _daily_frame(count: int = 5) -> pd.DataFrame:
    end = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=2)
    index = pd.DatetimeIndex([end - timedelta(days=count - 1 - item) for item in range(count)])
    values = [100 + item * .1 for item in range(count)]
    return pd.DataFrame({
        "Open": values, "High": [value + 1 for value in values],
        "Low": [value - 1 for value in values], "Close": values,
        "Volume": [1] * count,
    }, index=index)


def _td_rows():
    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    return [
        {
            "datetime": (now - timedelta(hours=offset)).strftime("%Y-%m-%d %H:%M:%S"),
            "open": "100", "high": "101", "low": "99", "close": "100", "volume": "1",
        }
        for offset in range(3)
    ]
