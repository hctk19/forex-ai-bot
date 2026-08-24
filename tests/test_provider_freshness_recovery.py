"""Yahoo/IG provider circuits, stale-cache recovery and source metadata."""

from __future__ import annotations

import io
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import pandas as pd
import pytest

from market_analyst.decision import ExecutionQuality
from market_analyst.ig_provider import IGMarket, IGMarketDataProvider, IGUnavailable
from market_analyst.market_data import (
    CandleSeries, MarketDataUnavailable, MultiTimeframeData,
    TwelveDataUnavailable, TwelveDataV2Provider,
)
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.runner import build_provider_snapshot
from market_analyst.yfinance_provider import (
    YFinanceProvider, _cached_dataset_requires_refresh,
    _expected_latest_completed_candle,
)

from test_final_ig_news_web_research import _IGTransport, _snapshot


IG_ENV = {
    "IG_API_KEY": "safe-api-key", "IG_IDENTIFIER": "safe-identifier",
    "IG_PASSWORD": "safe-password", "IG_ENVIRONMENT": "DEMO",
}


def test_twelvedata_plan_restriction_is_symbol_wide_persistent_and_falls_back(caplog):
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "TWELVEDATA_REQUEST_DELAY_SEC": "0", "TWELVEDATA_MAX_RETRIES": "0",
        "COMMODITY_TWELVEDATA_ENABLED": "true",
    }), caplog.at_level(logging.INFO):
        path = Path(directory) / "td.db"
        twelve = TwelveDataV2Provider("key", cache_path=path)
        twelve._perform_http_request = Mock(return_value={
            "status": "error", "message": "premium plan required",
        })
        yahoo = Mock()
        fallback = (
            _candle(datetime.now(UTC) - timedelta(minutes=10), 100),
            _candle(datetime.now(UTC) - timedelta(minutes=5), 101),
        )
        fallback_m15 = (
            _candle(datetime.now(UTC) - timedelta(minutes=30), 100),
            _candle(datetime.now(UTC) - timedelta(minutes=15), 101),
        )
        yahoo.get_completed_candles.side_effect = lambda _symbol, timeframe, *_args, **_kwargs: (
            fallback_m15 if timeframe == Timeframe.M15 else fallback
        )
        ig = Mock(configured=False)
        router = HybridMarketDataProvider(twelve, yahoo, ig)

        assert router.get_completed_candles("XAG/USD", Timeframe.M5, 2) == fallback
        twelve.reset_scan_metrics()
        assert router.get_completed_candles("XAG/USD", Timeframe.M15, 2) == fallback_m15
        assert twelve._perform_http_request.call_count == 1
        assert yahoo.get_completed_candles.call_count == 2
        assert router.effective_provider_name("XAG/USD", Timeframe.M15) == "yfinance"

        restarted = TwelveDataV2Provider("key", cache_path=path)
        restarted._perform_http_request = Mock()
        with pytest.raises(TwelveDataUnavailable, match="PLAN_RESTRICTION_ACTIVE"):
            restarted.get_completed_candles("XAG/USD", Timeframe.H1, 2)
        restarted._perform_http_request.assert_not_called()

    assert "TD_PLAN_RESTRICTION_OPEN | symbol=XAG/USD" in caplog.text
    assert "TD_PLAN_RESTRICTION_SKIP | symbol=XAG/USD | timeframe=15m" in caplog.text
    assert "MARKET_DATA_FALLBACK | symbol=XAG/USD | from=twelvedata | to=yfinance" in caplog.text


def test_yahoo_batch_rate_limit_opens_global_circuit_and_stops_batch_and_single_storm():
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "YF_RATE_LIMIT_CIRCUIT_SECONDS": "300",
    }):
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        provider._download_batch = Mock(side_effect=RuntimeError("YFRateLimitError: Too Many Requests"))
        provider._download = Mock()

        provider._refresh_batch(("EUR/USD", "GBP/USD"), Timeframe.M5, 2, period="5d")
        provider._refresh_batch(("AUD/USD", "NZD/USD"), Timeframe.M5, 2, period="5d")
        with pytest.raises(MarketDataUnavailable):
            provider.get_completed_candles("EUR/USD", Timeframe.M5, 2)

    assert provider._download_batch.call_count == 1
    provider._download.assert_not_called()
    assert provider._rate_limit_reason == "RATE_LIMITED"


def test_yahoo_stale_cache_remains_stale_during_circuit_and_recovers_after_cooldown(caplog):
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "YF_RATE_LIMIT_CIRCUIT_SECONDS": "300",
    }), caplog.at_level(logging.INFO, logger="market_analyst.yfinance"):
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        now = datetime.now(UTC)
        stale = (
            _candle(now - timedelta(hours=4, minutes=5), 100),
            _candle(now - timedelta(hours=4), 101),
        )
        provider._write_cache("BTC/USD", Timeframe.M5, 2, stale)
        calls = []

        def rate_limited(*_args):
            calls.append("rate")
            raise RuntimeError("YFRateLimitError: Too Many Requests")

        provider._download = rate_limited
        scan2 = provider.get_completed_candles("BTC/USD", Timeframe.M5, 2)
        assert scan2 == stale

        provider.reset_scan_metrics()
        scan3 = provider.get_completed_candles("BTC/USD", Timeframe.M5, 2)
        assert scan3 == stale
        assert calls == ["rate"]
        stale_snapshot = _m5_snapshot("BTC/USD", scan3)
        assert provider.execution_quality(stale_snapshot).data_is_fresh is False

        provider._rate_limit_until = 0.0
        provider.reset_scan_metrics()
        provider._download = Mock(return_value=_fresh_frame(Timeframe.M5, 3))
        scan4 = provider.get_completed_candles("BTC/USD", Timeframe.M5, 2)
        metadata = provider.freshness_metadata(
            "BTC/USD", Timeframe.M5, 2, freshness_limit_seconds=900,
        )

    assert scan4[-1].timestamp > stale[-1].timestamp
    assert provider.execution_quality(_m5_snapshot("BTC/USD", scan4)).data_is_fresh is True
    assert provider._rate_limit_reason is None
    assert metadata["refresh_attempted"] is True
    assert metadata["refresh_result"] == "SUCCESS"
    assert metadata["cache_used"] is False
    assert "YF_CIRCUIT_OPEN | reason=RATE_LIMITED" in caplog.text
    assert "YF_CIRCUIT_SKIP | symbol=BTC/USD | timeframe=5m" in caplog.text
    assert "YF_CIRCUIT_RECOVERED | reason=SUCCESSFUL_FETCH" in caplog.text


def test_timeframe_aware_cache_uses_expected_completed_candle_and_closed_session():
    now = datetime(2026, 8, 17, 12, 7, tzinfo=UTC)  # Monday
    expected_m5 = datetime(2026, 8, 17, 12, 0, tzinfo=UTC)
    assert _expected_latest_completed_candle("BTC/USD", Timeframe.M5, now) == expected_m5
    assert _expected_latest_completed_candle("BTC/USD", Timeframe.DAILY, now) == datetime(2026, 8, 16, tzinfo=UTC)
    assert _expected_latest_completed_candle("BTC/USD", Timeframe.WEEKLY, now) == datetime(2026, 8, 10, tzinfo=UTC)

    fetched = now - timedelta(hours=2)
    expires = now - timedelta(hours=1)
    current = (_candle(expected_m5, 100),)
    old = (_candle(expected_m5 - timedelta(minutes=5), 100),)
    assert not _cached_dataset_requires_refresh(
        "BTC/USD", Timeframe.M5, current, fetched, expires,
        minimum_refresh_seconds=900, now=now,
    )
    assert _cached_dataset_requires_refresh(
        "BTC/USD", Timeframe.M5, old, now, now + timedelta(hours=1),
        minimum_refresh_seconds=900, now=now,
    )

    saturday = datetime(2026, 8, 15, 12, tzinfo=UTC)
    assert _expected_latest_completed_candle("EUR/USD", Timeframe.M5, saturday) is None
    assert not _cached_dataset_requires_refresh(
        "EUR/USD", Timeframe.M5, old, fetched, expires,
        minimum_refresh_seconds=900, now=saturday,
    )


def test_router_records_actual_yfinance_effective_source_after_ig_and_td_fallback():
    candles = (
        _candle(datetime.now(UTC) - timedelta(minutes=10), 100),
        _candle(datetime.now(UTC) - timedelta(minutes=5), 101),
    )
    ig = Mock(configured=True, authenticated=True)
    ig.discover_market.return_value = IGMarket("XAU/USD", "Spot Gold", "EPIC.GOLD", "XAUUSD")
    ig.get_completed_candles.side_effect = IGUnavailable(
        "IG_HISTORICAL_UNAVAILABLE", category="IG_HISTORICAL_UNAVAILABLE",
    )
    ig.execution_quality.return_value = ExecutionQuality(
        70, None, True, provider="IG",
    )
    twelve = Mock()
    twelve.get_completed_candles.side_effect = MarketDataUnavailable("TD unavailable")
    yahoo = Mock()
    yahoo.get_completed_candles.return_value = candles
    yahoo.cache_fetched_at.return_value = datetime.now(UTC)
    yahoo.freshness_metadata.return_value = {"effective_provider": "yfinance"}
    router = HybridMarketDataProvider(twelve, yahoo, ig)

    snapshot = build_provider_snapshot(
        "XAU/USD", router, limit=2, timeframes=(Timeframe.M5,),
    )
    metadata = router.freshness_metadata("XAU/USD", Timeframe.M5, 2)
    execution = router.execution_quality(snapshot, allow_http=False)

    assert router.provider_name("XAU/USD") == "ig"
    assert router.effective_provider_name("XAU/USD", Timeframe.M5) == "yfinance"
    assert snapshot.get(Timeframe.M5).provider == "yfinance"
    assert metadata["primary_provider"] == "ig"
    assert metadata["effective_provider"] == "yfinance"
    assert execution.provider == "yfinance"


def test_ig_account_historical_allowance_opens_global_historical_only_circuit(caplog):
    transport = _AllowanceTransport()
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        **IG_ENV, "IG_HISTORICAL_CIRCUIT_SECONDS": "1800",
    }), caplog.at_level(logging.INFO, logger="market_analyst.ig"):
        provider = IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db", transport=transport,
        )
        provider._markets["XAU/USD"] = IGMarket("XAU/USD", "Spot Gold", "EPIC.GOLD", "XAUUSD")
        with pytest.raises(IGUnavailable):
            provider.get_completed_candles("XAU/USD", Timeframe.M5, 1)
        with pytest.raises(IGUnavailable):
            provider.get_completed_candles("XAU/USD", Timeframe.M15, 1)

        quote = provider.execution_quality(_snapshot("XAU/USD"), allow_http=True)
        discovered = provider.discover_market("BRENT")

    assert transport.price_calls == 1
    assert quote.reference_price == 2500.0
    assert discovered is not None
    assert "IG_HISTORICAL_CIRCUIT_OPEN | reason=ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED" in caplog.text
    assert "IG_HISTORICAL_CIRCUIT_SKIP | symbol=XAU/USD | timeframe=15m" in caplog.text


def test_ig_historical_circuit_allows_one_probe_after_cooldown_and_recovers():
    transport = _AllowanceTransport()
    with TemporaryDirectory() as directory, patch.dict("os.environ", IG_ENV):
        provider = IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db", transport=transport,
        )
        provider._markets["XAU/USD"] = IGMarket("XAU/USD", "Spot Gold", "EPIC.GOLD", "XAUUSD")
        with pytest.raises(IGUnavailable):
            provider.get_completed_candles("XAU/USD", Timeframe.M5, 1)

        provider._historical_circuit_until = 0.0
        provider.reset_scan_metrics()
        transport.allowance_exceeded = False
        candles = provider.get_completed_candles("XAU/USD", Timeframe.M5, 1)

    assert len(candles) == 1
    assert transport.price_calls == 2
    assert provider._historical_circuit_reason is None


def test_other_ig_403_does_not_open_historical_allowance_circuit():
    transport = _AllowanceTransport(error_code="error.public-api.some-other-forbidden")
    with TemporaryDirectory() as directory, patch.dict("os.environ", IG_ENV):
        provider = IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db", transport=transport,
        )
        provider._markets["XAU/USD"] = IGMarket("XAU/USD", "Spot Gold", "EPIC.GOLD", "XAUUSD")
        for _ in range(2):
            with pytest.raises(IGUnavailable):
                provider.get_completed_candles("XAU/USD", Timeframe.M5, 1)

    assert transport.price_calls == 2
    assert provider._historical_circuit_reason is None


class _AllowanceTransport(_IGTransport):
    def __init__(self, *, error_code="error.public-api.exceeded-account-historical-data-allowance"):
        super().__init__()
        self.error_code = error_code
        self.allowance_exceeded = True
        self.price_calls = 0

    def __call__(self, request, timeout):
        if "/prices/" in request.full_url:
            self.price_calls += 1
            if self.allowance_exceeded:
                body = json.dumps({
                    "errorCode": self.error_code,
                    "message": "Historical request forbidden",
                }).encode()
                raise HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(body))
        return super().__call__(request, timeout)


def _candle(timestamp: datetime, close: float) -> Candle:
    return Candle(timestamp, close - .1, close + .2, close - .2, close, 1)


def _fresh_frame(timeframe: Timeframe, count: int) -> pd.DataFrame:
    seconds = YFinanceProvider.SECONDS[timeframe]
    now = datetime.now(UTC)
    end = datetime.fromtimestamp((int(now.timestamp()) // seconds) * seconds - seconds, tz=UTC)
    index = pd.DatetimeIndex([
        end - timedelta(seconds=seconds * (count - 1 - item))
        for item in range(count)
    ])
    values = [100 + item for item in range(count)]
    return pd.DataFrame({
        "Open": values, "High": [value + .2 for value in values],
        "Low": [value - .2 for value in values], "Close": values,
        "Volume": [1] * count,
    }, index=index)


def _m5_snapshot(symbol: str, candles) -> MultiTimeframeData:
    now = datetime.now(UTC)
    return MultiTimeframeData(symbol, {
        Timeframe.M5: CandleSeries(symbol, Timeframe.M5, tuple(candles), "yfinance", now),
    }, now)
