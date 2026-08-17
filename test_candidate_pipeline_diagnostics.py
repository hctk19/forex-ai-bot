"""Non-invasive candidate and provider failure diagnostics regressions."""

from __future__ import annotations

import io
import json
import logging
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import pytest

from market_analyst.app import _candidate_diagnostic, _trend_trace_diagnostic, scan_once
from market_analyst.decision import ExecutionQuality
from market_analyst.ig_provider import (
    IGMarket, IGMarketDataProvider, IGUnavailable, _classify_ig_http_error,
)
from market_analyst.market_data import (
    TwelveDataRateLimited, TwelveDataUnavailable, TwelveDataV2Provider,
)
from market_analyst.models import Decision, SetupQuality, Timeframe
from market_analyst.provider_router import HybridMarketDataProvider

from test_final_ig_news_web_research import _IGTransport, _snapshot
from test_trade_plan_and_final_ai_review import _Provider, _candidate, _single_asset_runtime


IG_ENV = {
    "IG_API_KEY": "safe-api-key", "IG_IDENTIFIER": "safe-identifier",
    "IG_PASSWORD": "safe-password", "IG_ENVIRONMENT": "DEMO",
}


def test_noncommodity_router_preserves_yfinance_data_and_execution_behavior():
    expected_candles = ("unchanged-yahoo-candles",)
    expected_execution = ExecutionQuality(81, True, True, provider="yfinance")
    twelve = Mock()
    yahoo = Mock()
    yahoo.get_completed_candles.return_value = expected_candles
    yahoo.execution_quality.return_value = expected_execution
    ig = Mock(configured=True)
    router = HybridMarketDataProvider(twelve, yahoo, ig)

    assert router.get_completed_candles("EUR/USD", Timeframe.H1, 100) is expected_candles
    assert router.execution_quality(_snapshot("EUR/USD"), allow_http=True) is expected_execution
    ig.discover_market.assert_not_called()
    twelve.get_completed_candles.assert_not_called()
    twelve.execution_quality.assert_not_called()


def test_candidate_diagnostic_is_read_only_and_identifies_quality_gate():
    original = _candidate(Decision.BUY)
    blocked = replace(
        original, decision=Decision.WAIT, trade_idea=None, setup_quality=SetupQuality.B,
        summary="WAIT: Kurulum oluşuyor ancak A/A+ işlem kalitesi için ek teyit gerekiyor.",
        waiting_conditions=("Kurulum oluşuyor ancak A/A+ işlem kalitesi için ek teyit gerekiyor.",),
    )
    before = blocked
    diagnostic = _candidate_diagnostic(
        blocked, raw_direction="BUY",
        execution=ExecutionQuality(80, True, True, provider="yfinance"),
        provider_name="yfinance",
    )
    assert blocked == before
    assert {key: diagnostic[key] for key in (
        "symbol", "raw_direction", "confidence", "quality", "blocked_at",
        "reason", "provider", "market_open", "data_fresh",
    )} == {
        "symbol": "NAS100", "raw_direction": "BUY", "confidence": 81,
        "quality": "B", "blocked_at": "QUALITY_THRESHOLD",
        "reason": "Kurulum oluşuyor ancak A/A+ işlem kalitesi için ek teyit gerekiyor.",
        "provider": "yfinance", "market_open": "unknown", "data_fresh": "true",
    }


def test_candidate_trace_and_aggregate_are_in_live_scan_without_decision_change(caplog):
    candidate = _candidate(Decision.BUY)
    blocked = replace(
        candidate, decision=Decision.WAIT, trade_idea=None, setup_quality=SetupQuality.B,
        summary="WAIT: Kurulum oluşuyor ancak A/A+ işlem kalitesi için ek teyit gerekiyor.",
        waiting_conditions=("Kurulum oluşuyor ancak A/A+ işlem kalitesi için ek teyit gerekiyor.",),
    )
    reviewer = Mock(metrics=lambda: {})
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "V2_STATE_DIR": directory, "AI_TRADE_REVIEW_REQUIRED": "true",
    }), _single_asset_runtime(blocked), caplog.at_level(logging.INFO):
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(),
            trade_reviewer=reviewer,
        )
    assert counts["WAIT"] == 1 and counts["BUY"] == 0
    reviewer.review_candidate.assert_not_called()
    assert "CANDIDATE_TRACE | symbol=NAS100 | raw_direction=BUY" in caplog.text
    assert "quality=B | blocked_at=QUALITY_THRESHOLD" in caplog.text
    assert "CANDIDATE_BLOCKERS | NO_DIRECTION=0" in caplog.text
    assert "QUALITY_THRESHOLD=1" in caplog.text


def test_trend_trace_explains_existing_block_without_changing_trade_output(caplog):
    candidate = _candidate(Decision.SELL)
    context = dict(candidate.review_context)
    context["timeframe_trends"] = {
        "1w": "bearish", "1d": "bearish", "4h": "bearish",
        "1h": "bearish", "15m": "bullish", "5m": "bullish",
    }
    context["market_structure"] = {"context": {"bias": "bearish"}}
    reason = "Çoklu zaman dilimi trend uyumunun oluşması beklenmeli."
    blocked = replace(
        candidate, decision=Decision.WAIT, trade_idea=None, setup_quality=SetupQuality.B,
        summary=f"WAIT: {reason}", waiting_conditions=(reason,), review_context=context,
    )
    before = blocked
    trace = _trend_trace_diagnostic(blocked, "SELL")

    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "V2_STATE_DIR": directory, "AI_TRADE_REVIEW_REQUIRED": "true",
    }), _single_asset_runtime(blocked), caplog.at_level(logging.INFO):
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(),
            trade_reviewer=Mock(metrics=lambda: {}),
        )

    assert blocked == before
    assert counts["WAIT"] == 1 and counts["BUY"] == 0 and counts["SELL"] == 0
    assert trace["bull_weight"] == 15 and trace["bear_weight"] == 85
    assert "TREND_TRACE | symbol=NAS100 | candidate=SELL" in caplog.text
    assert "M5=BULLISH | M15=BULLISH | H1=BEARISH | H4=BEARISH | D1=BEARISH" in caplog.text
    assert "bull_weight=15 | bear_weight=85" in caplog.text
    assert "required_alignment=ALIGNED_OR_H1+M15/M5 | actual_alignment=MIXED_85 | result=BLOCK" in caplog.text


def test_ig_candle_success_emits_safe_telemetry(caplog):
    transport = _IGTransport()
    with TemporaryDirectory() as directory, patch.dict("os.environ", IG_ENV), \
         caplog.at_level(logging.INFO):
        provider = IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db", transport=transport,
        )
        provider._markets["XAU/USD"] = IGMarket("XAU/USD", "Spot Gold", "EPIC.GOLD", "XAUUSD")
        candles = provider.get_completed_candles("XAU/USD", Timeframe.M5, 1)
    assert len(candles) == 1
    assert "IG_CANDLES | symbol=XAU/USD | timeframe=5m | epic=EPIC.GOLD | rows=1" in caplog.text
    assert "latest_timestamp=" in caplog.text and "status=SUCCESS" in caplog.text
    assert not any(secret in caplog.text for secret in IG_ENV.values() if secret != "DEMO")


def test_ig_path_style_historical_request_uses_version_2_and_parses_candles():
    class Version2OnlyTransport(_IGTransport):
        def __init__(self):
            super().__init__()
            self.historical_requests = []

        def __call__(self, request, timeout):
            if "/prices/" in request.full_url:
                assert request.get_header("Version") == "2"
                self.historical_requests.append(request)
            return super().__call__(request, timeout)

    transport = Version2OnlyTransport()
    with TemporaryDirectory() as directory, patch.dict("os.environ", IG_ENV):
        provider = IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db", transport=transport,
        )
        provider._markets["XAU/USD"] = IGMarket("XAU/USD", "Spot Gold", "EPIC.GOLD", "XAUUSD")
        candles = provider.get_completed_candles("XAU/USD", Timeframe.M5, 1)

    assert len(candles) == 1 and candles[0].close == 2500.0
    assert len(transport.historical_requests) == 1
    request = transport.historical_requests[0]
    assert request.full_url.endswith("/prices/EPIC.GOLD/MINUTE_5/3")
    assert request.get_header("Version") == "2"


@pytest.mark.parametrize(
    ("code", "message", "status", "endpoint", "expected"),
    (
        ("error.public-api.exceeded-account-allowance", "allowance exceeded", 429, "/prices/E/5", "IG_RATE_LIMITED"),
        ("error.security.client-token-invalid", "session expired", 401, "/prices/E/5", "IG_AUTH_UNAVAILABLE"),
        ("error.market.closed", "market is closed", 400, "/markets/E", "IG_MARKET_CLOSED"),
        ("error.invalid.resolution", "unsupported resolution", 400, "/prices/E/5", "IG_UNSUPPORTED_RESOLUTION"),
        ("error.invalid.epic", "invalid epic", 404, "/prices/E/5", "IG_UNSUPPORTED_EPIC"),
        ("error.prices.unavailable", "prices unavailable", 500, "/prices/E/5", "IG_HISTORICAL_UNAVAILABLE"),
        ("error.snapshot.unavailable", "quote unavailable", 500, "/markets/E", "IG_QUOTE_UNAVAILABLE"),
        ("unexpected", "unexpected", 500, "/other", "IG_UNKNOWN_ERROR"),
    ),
)
def test_ig_http_errors_have_explicit_classification(code, message, status, endpoint, expected):
    assert _classify_ig_http_error(code, message, status=status, endpoint=endpoint) == expected


def test_ig_price_error_logs_provider_code_without_secrets(caplog):
    class ErrorTransport(_IGTransport):
        def __call__(self, request, timeout):
            if "/prices/" in request.full_url:
                body = json.dumps({
                    "errorCode": "error.invalid.resolution",
                    "message": "Unsupported historical resolution",
                }).encode()
                raise HTTPError(request.full_url, 400, "Bad Request", {}, io.BytesIO(body))
            return super().__call__(request, timeout)

    with TemporaryDirectory() as directory, patch.dict("os.environ", IG_ENV), \
         caplog.at_level(logging.INFO):
        provider = IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db", transport=ErrorTransport(),
        )
        provider._markets["BRENT"] = IGMarket("BRENT", "Brent", "EPIC.BRENT", "UKOIL")
        with pytest.raises(IGUnavailable) as caught:
            provider.get_completed_candles("BRENT", Timeframe.M15, 10)
    assert caught.value.category == "IG_UNSUPPORTED_RESOLUTION"
    assert (
        "IG_PRICE_ERROR | symbol=BRENT | epic=EPIC.BRENT | timeframe=15m | "
        "resolution=MINUTE_15 | http_status=400 | error_code=error.invalid.resolution"
    ) in caplog.text
    assert "classification=IG_UNSUPPORTED_RESOLUTION" in caplog.text
    assert not any(secret in caplog.text for secret in IG_ENV.values() if secret != "DEMO")


def test_market_closed_quote_is_not_historical_unavailable():
    class ClosedTransport(_IGTransport):
        def __call__(self, request, timeout):
            if "/markets/" in request.full_url and "/markets?" not in request.full_url:
                return type("Response", (), {
                    "headers": {}, "read": lambda self: json.dumps({
                        "snapshot": {"marketStatus": "CLOSED"},
                    }).encode(),
                })()
            return super().__call__(request, timeout)

    with TemporaryDirectory() as directory, patch.dict("os.environ", IG_ENV):
        provider = IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db", transport=ClosedTransport(),
        )
        provider._markets["XAU/USD"] = IGMarket("XAU/USD", "Spot Gold", "EPIC.GOLD", "XAUUSD")
        candles = provider.get_completed_candles("XAU/USD", Timeframe.M5, 1)
        execution = provider.execution_quality(_snapshot("XAU/USD"), allow_http=True)
    assert len(candles) == 1
    assert execution.market_open is False
    assert execution.spread_is_acceptable is False
    assert execution.notes and execution.provider == "IG"


def test_twelvedata_rate_limit_opens_persistent_symbol_timeframe_circuit():
    error = HTTPError(
        "https://api.twelvedata.com/time_series", 429, "Too Many Requests",
        {"Retry-After": "0"}, io.BytesIO(b'{"message":"rate limited"}'),
    )
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "TWELVEDATA_MAX_RETRIES": "0", "TWELVEDATA_429_MAX_RETRIES": "0",
        "TWELVEDATA_REQUEST_DELAY_SEC": "0", "TWELVEDATA_PROVIDER_COOLDOWN_SEC": "0",
        "TWELVEDATA_ROUTE_CIRCUIT_SEC": "900",
    }):
        path = Path(directory) / "td.db"
        first = TwelveDataV2Provider("key", cache_path=path)
        first._perform_http_request = Mock(side_effect=error)
        with pytest.raises(TwelveDataRateLimited):
            first.get_completed_candles("XAU/USD", Timeframe.M5, 10)
        assert first._perform_http_request.call_count == 1

        TwelveDataV2Provider._cooldown_until = 0.0
        restarted = TwelveDataV2Provider("key", cache_path=path)
        restarted._perform_http_request = Mock()
        with pytest.raises(TwelveDataUnavailable, match="TWELVEDATA_CIRCUIT_OPEN"):
            restarted.get_completed_candles("XAU/USD", Timeframe.M5, 10)
        restarted._perform_http_request.assert_not_called()
        TwelveDataV2Provider._cooldown_until = 0.0
        TwelveDataV2Provider._next_request_at = 0.0
