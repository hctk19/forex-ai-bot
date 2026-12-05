"""Production ``python main.py`` wiring and safe IG startup diagnostics."""

from __future__ import annotations

import io
import json
import logging
import os
import runpy
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import pytest

from market_analyst import app
from market_analyst.ig_provider import IGMarket, IGMarketDataProvider, IGUnavailable
from market_analyst.models import Timeframe
from market_analyst.provider_router import HybridMarketDataProvider

from test_final_ig_news_web_research import _IGTransport, _snapshot


IG_ENV = {
    "IG_API_KEY": "runtime-api-secret",
    "IG_IDENTIFIER": "runtime-identifier-secret",
    "IG_PASSWORD": "runtime-password-secret",
    "IG_ENVIRONMENT": "DEMO",
}


def test_repository_root_main_executes_market_analyst_application_main():
    root_main = Path(__file__).resolve().parents[1] / "main.py"
    previous = sys.modules.pop("scanner", None)
    try:
        with patch("market_analyst.app.main") as application_main:
            runpy.run_path(str(root_main), run_name="__main__")
    finally:
        sys.modules.pop("scanner", None)
        if previous is not None:
            sys.modules["scanner"] = previous
    application_main.assert_called_once_with()


def test_application_startup_calls_provider_once_and_scans_with_same_instance():
    provider = Mock()
    with patch("market_analyst.app.quiet_seconds", return_value=0), patch.dict(os.environ, {"RUN_ONCE": "true", "SCAN_INTERVAL_SEC": "300"}), \
         patch("market_analyst.app.HybridMarketDataProvider", return_value=provider) as constructor, \
         patch("market_analyst.app.scan_once", return_value={}) as scan:
        app.main()
    constructor.assert_called_once_with()
    provider.startup.assert_called_once_with()
    scan.assert_called_once_with(provider=provider)
    assert scan.call_args.kwargs["provider"] is provider


def test_hybrid_startup_is_idempotent():
    ig = Mock()
    router = HybridMarketDataProvider(Mock(), Mock(), ig)
    router.startup()
    router.startup()
    ig.startup.assert_called_once_with()


def test_missing_ig_environment_logs_safe_config_and_reason(caplog):
    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        "IG_API_KEY": "", "IG_IDENTIFIER": "", "IG_PASSWORD": "",
        "IG_ENVIRONMENT": "DEMO", "V2_STATE_DIR": directory,
    }), caplog.at_level(logging.INFO):
        IGMarketDataProvider(cache_path=Path(directory) / "ig.db").startup()
    assert "IG_CONFIG | api_key_present=false | identifier_present=false | password_present=false | environment=DEMO" in caplog.text
    assert "IG_STATUS | environment=DEMO | authenticated=false" in caplog.text
    assert "IG_AUTH_STATUS | status=FAILED | reason=MISSING_CREDENTIALS" in caplog.text


def test_environment_is_read_immediately_before_application_provider_construction():
    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        **IG_ENV, "V2_STATE_DIR": directory,
    }):
        provider = HybridMarketDataProvider(state_dir=directory)
    assert provider.ig.api_key == IG_ENV["IG_API_KEY"]
    assert provider.ig.identifier == IG_ENV["IG_IDENTIFIER"]
    assert provider.ig.password == IG_ENV["IG_PASSWORD"]
    assert provider.ig.environment == "DEMO"


def test_successful_authentication_logs_safe_http_and_authenticated_status(caplog):
    transport = _IGTransport()
    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        **IG_ENV, "V2_STATE_DIR": directory,
    }), caplog.at_level(logging.INFO):
        provider = IGMarketDataProvider(cache_path=Path(directory) / "ig.db", transport=transport)
        provider.startup()
    assert "IG_AUTH_HTTP | status=200 | success=true" in caplog.text
    assert "IG_STATUS | environment=DEMO | authenticated=true" in caplog.text
    assert transport.session_calls == 1
    _assert_no_credentials(caplog.text)


def test_failed_authentication_logs_safe_provider_diagnostic(caplog):
    def denied(request, timeout):
        body = json.dumps({
            "errorCode": "error.security.invalid-details",
            "message": f"Login rejected for {IG_ENV['IG_IDENTIFIER']} with {IG_ENV['IG_PASSWORD']}",
        }).encode()
        raise HTTPError(request.full_url, 401, "Unauthorized", {}, io.BytesIO(body))

    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        **IG_ENV, "V2_STATE_DIR": directory,
    }), caplog.at_level(logging.INFO):
        provider = IGMarketDataProvider(cache_path=Path(directory) / "ig.db", transport=denied)
        provider.startup()
    assert "IG_AUTH_HTTP | status=401 | success=false" in caplog.text
    assert "IG_STATUS | environment=DEMO | authenticated=false" in caplog.text
    assert "reason=HTTP_ERROR" in caplog.text
    assert "provider_code=error.security.invalid-details" in caplog.text
    assert "provider_message=Login rejected for [REDACTED] with [REDACTED]" in caplog.text
    _assert_no_credentials(caplog.text)


@pytest.mark.parametrize("symbol", ("XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS"))
def test_discovered_commodity_logs_and_routes_to_ig_exactly_once(symbol, caplog):
    transport = _IGTransport()
    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        **IG_ENV, "V2_STATE_DIR": directory,
    }), caplog.at_level(logging.INFO):
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db", transport=transport)
        router = HybridMarketDataProvider(Mock(), Mock(), ig)
        router.startup()
        assert router.provider_for(symbol) is ig
        assert router.provider_for(symbol) is ig
    assert f"IG_MARKET_DISCOVERY | symbol={symbol} | status=FOUND" in caplog.text
    route = f"MARKET_DATA_ROUTE | symbol={symbol} | primary=ig | reason=DISCOVERY_FOUND"
    assert caplog.text.count(route) == 1


def test_xau_full_application_provider_path_uses_ig_candles_and_midpoint_before_twelvedata(caplog):
    transport = _IGTransport()
    twelve = Mock()
    yahoo = Mock()
    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        **IG_ENV, "V2_STATE_DIR": directory,
    }), caplog.at_level(logging.INFO):
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db", transport=transport)
        provider = HybridMarketDataProvider(twelve, yahoo, ig)
        provider.startup()
        assert provider.provider_for("XAU/USD") is ig
        candles = provider.get_completed_candles("XAU/USD", Timeframe.M5, 1)
        quality = provider.execution_quality(_snapshot("XAU/USD"), allow_http=True)
    assert len(candles) == 1
    assert quality.provider == "IG"
    assert quality.reference_price == 2500.0
    assert quality.reference_price == (quality.bid + quality.ask) / 2
    twelve.get_completed_candles.assert_not_called()
    twelve.execution_quality.assert_not_called()
    assert "MARKET_DATA_ROUTE | symbol=XAU/USD | primary=ig | reason=DISCOVERY_FOUND" in caplog.text


def test_not_configured_route_and_runtime_data_failure_emit_explicit_fallback(caplog):
    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        "IG_API_KEY": "", "IG_IDENTIFIER": "", "IG_PASSWORD": "",
        "V2_STATE_DIR": directory,
    }), caplog.at_level(logging.INFO):
        twelve = Mock()
        router = HybridMarketDataProvider(twelve, Mock(), state_dir=directory)
        assert router.provider_for("XAU/USD") is twelve
    assert "MARKET_DATA_ROUTE | symbol=XAU/USD | primary=twelvedata | reason=IG_NOT_CONFIGURED" in caplog.text
    assert "MARKET_DATA_FALLBACK | symbol=XAU/USD | from=ig | to=twelvedata | reason=IG_NOT_CONFIGURED" in caplog.text

    caplog.clear()
    ig = Mock(configured=True, authenticated=True)
    ig.discover_market.return_value = IGMarket("XAU/USD", "Spot Gold", "EPIC", "XAUUSD")
    ig.get_completed_candles.side_effect = IGUnavailable("IG_EMPTY_DATA")
    twelve = Mock()
    twelve.get_completed_candles.return_value = ("fallback-candle",)
    router = HybridMarketDataProvider(twelve, Mock(), ig)
    with caplog.at_level(logging.INFO):
        result = router.get_completed_candles("XAU/USD", Timeframe.M5, 1)
    assert result == ("fallback-candle",)
    assert "MARKET_DATA_FALLBACK | symbol=XAU/USD | from=ig | to=twelvedata | reason=IG_DATA_UNAVAILABLE" in caplog.text


def _assert_no_credentials(log_text: str) -> None:
    for secret in IG_ENV.values():
        if secret != "DEMO":
            assert secret not in log_text
