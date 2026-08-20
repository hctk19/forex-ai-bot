"""Final regressions for commodity timestamp and canonical readiness truth."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlparse

import pytest

from market_analyst.market_data import (
    MarketDataUnavailable, TwelveDataV2Provider, _provider_timestamp,
)
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import (
    COMMODITY_TIMEFRAMES, HybridMarketDataProvider,
)
from market_analyst.yfinance_provider import (
    YFinanceProvider, _expected_latest_completed_candle,
)


NOW = datetime(2026, 8, 20, 15, 37, tzinfo=UTC)
LIMITS = {
    Timeframe.WEEKLY: 604800, Timeframe.DAILY: 86400,
    Timeframe.H4: 43200, Timeframe.H1: 14400,
    Timeframe.M15: 7200, Timeframe.M5: 1800,
}


class _FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def _series(timeframe: Timeframe, *, latest=None, count=260, base=100.0):
    latest = latest or _expected_latest_completed_candle("WTI", timeframe, NOW)
    step = timedelta(seconds=YFinanceProvider.SECONDS[timeframe])
    return tuple(
        Candle(
            latest - step * (count - index - 1),
            base + index * .01, base + index * .01 + .2,
            base + index * .01 - .2, base + index * .01 + .05, 10,
        )
        for index in range(count)
    )


class _Store:
    def __init__(self):
        self.values = {}
        self.sources = {}

    def completed_candles(self, symbol, timeframe, limit, *, sources):
        if self.sources.get((symbol, timeframe)) not in set(sources):
            return ()
        return tuple(self.values.get((symbol, timeframe), ())[-limit:])

    def upsert(self, symbol, timeframe, candles, *, source):
        self.values[(symbol, timeframe)] = tuple(candles)
        self.sources[(symbol, timeframe)] = source
        return len(tuple(candles))


class _TD:
    def __init__(self, values=None, *, restricted=()):
        self.values = values or {}
        self.restricted = set(restricted)
        self.calls = []

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        if symbol in self.restricted:
            raise MarketDataUnavailable("TWELVEDATA_PLAN_RESTRICTION")
        values = self.values.get((symbol, timeframe))
        if values is None:
            raise MarketDataUnavailable("TWELVEDATA_UNAVAILABLE")
        return values[-limit:]

    def plan_restriction_active(self, symbol):
        return symbol in self.restricted

    def log_plan_restriction_skip(self, *_args):
        return None


class _IG:
    configured = False
    authenticated = False

    def __init__(self, *, circuit=False, delayed=False):
        self.candle_store = _Store()
        self.circuit = circuit
        self.delayed = delayed

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        persisted = self.candle_store.completed_candles(
            symbol, timeframe, limit, sources=("IG_STREAM", "IG_REST"),
        )
        if len(persisted) >= limit:
            return persisted
        if self.circuit:
            raise MarketDataUnavailable("IG_HISTORICAL_CIRCUIT_OPEN")
        raise MarketDataUnavailable("IG_UNAVAILABLE")

    def canonical_warmup_status(self):
        return ({"ready": False},)

    def dealing_status(self, _symbol):
        return {"delayed_price": self.delayed, "price_connected": self.delayed}


class _Yahoo:
    def __init__(self, values=None, *, unavailable=()):
        self.values = values or {}
        self.unavailable = set(unavailable)
        self.calls = []

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        if (symbol, timeframe) in self.unavailable:
            raise MarketDataUnavailable("YFINANCE_UNAVAILABLE")
        values = self.values.get((symbol, timeframe))
        if values is None:
            raise MarketDataUnavailable("YFINANCE_UNAVAILABLE")
        return values[-limit:]


def _all_series(symbol, base=100.0):
    return {
        (symbol, timeframe): _series(
            timeframe,
            latest=_expected_latest_completed_candle(symbol, timeframe, NOW),
            base=base,
        )
        for timeframe in COMMODITY_TIMEFRAMES
    }


def _load_all(router, symbol):
    router.begin_scan(symbol)
    for timeframe in COMMODITY_TIMEFRAMES:
        router.get_completed_candles(
            symbol, timeframe, 260,
            minimum_refresh_seconds=LIMITS[timeframe],
        )
    return next(
        item for item in router.commodity_data_status()
        if item["symbol"] == symbol
    )


def test_twelvedata_exchange_wall_clock_is_normalized_to_real_utc():
    assert _provider_timestamp(
        "2026-08-21 01:20:00", "Australia/Sydney",
    ) == "2026-08-20T15:20:00+00:00"


def test_twelvedata_requests_utc_and_rejects_future_completed_candle(monkeypatch, caplog):
    import market_analyst.market_data as module

    monkeypatch.setattr(module, "datetime", _FrozenDateTime)
    monkeypatch.setenv("TWELVEDATA_REQUEST_DELAY_SEC", "0")
    with TemporaryDirectory() as directory:
        provider = TwelveDataV2Provider(
            "key", cache_path=Path(directory) / "td.sqlite3",
        )
        queries = []

        def response(request):
            query = parse_qs(urlparse(request.full_url).query)
            queries.append(query)
            return {"values": [
                {"datetime": "2026-08-20 15:40:00", "open": "11", "high": "12", "low": "10", "close": "11"},
                {"datetime": "2026-08-20 15:30:00", "open": "10", "high": "11", "low": "9", "close": "10"},
            ]}

        provider._perform_http_request = response
        with caplog.at_level(logging.WARNING, logger="market_analyst.twelvedata"):
            candles = provider.get_completed_candles("XAU/USD", Timeframe.M5, 1)

    assert queries[0]["timezone"] == ["UTC"]
    assert [item.timestamp for item in candles] == [datetime(2026, 8, 20, 15, 30, tzinfo=UTC)]
    assert "FUTURE_CANDLE_REJECTED" in caplog.text


def test_xau_selected_twelvedata_is_finally_usable_despite_old_ig_warmup(monkeypatch):
    import market_analyst.provider_router as module

    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    router = HybridMarketDataProvider(_TD(_all_series("XAU/USD")), _Yahoo(), _IG())
    status = _load_all(router, "XAU/USD")
    assert status["usable_for_analysis"] is True
    assert status["reference_ready"] is True
    assert status["readiness_reason"] == "READY"
    assert set(status["selected_providers"]) == {
        f"{timeframe.value}:twelvedata" for timeframe in COMMODITY_TIMEFRAMES
    }


@pytest.mark.parametrize("timeframe", (Timeframe.M15, Timeframe.H1, Timeframe.H4))
def test_wti_real_completed_bar_within_provider_tolerance_is_accepted(monkeypatch, timeframe):
    import market_analyst.provider_router as module

    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    expected = _expected_latest_completed_candle("WTI", timeframe, NOW)
    latest = expected - timedelta(seconds=YFinanceProvider.SECONDS[timeframe])
    td = _TD({("WTI", timeframe): _series(timeframe, latest=latest)})
    router = HybridMarketDataProvider(td, _Yahoo(), _IG())
    candles = router.get_completed_candles(
        "WTI", timeframe, 260,
        minimum_refresh_seconds=LIMITS[timeframe],
    )
    assert len(candles) == 260
    assert router._commodity_tf[("WTI", timeframe)]["provider"] == "twelvedata"


@pytest.mark.parametrize("symbol", ("BRENT", "NATGAS"))
def test_persisted_ig_m5_survives_historical_circuit_and_fallback_htf_is_usable(monkeypatch, symbol):
    import market_analyst.provider_router as module

    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    ig = _IG(circuit=True)
    ig.candle_store.values[(symbol, Timeframe.M5)] = _series(
        Timeframe.M5,
        latest=_expected_latest_completed_candle(symbol, Timeframe.M5, NOW),
    )
    ig.candle_store.sources[(symbol, Timeframe.M5)] = "IG_STREAM"
    yahoo_values = _all_series(symbol, 200)
    yahoo_values.pop((symbol, Timeframe.M5))
    td_symbol = "XBR/USD" if symbol == "BRENT" else "NATGAS"
    router = HybridMarketDataProvider(
        _TD(restricted={td_symbol}), _Yahoo(yahoo_values), ig,
    )
    status = _load_all(router, symbol)
    assert status["timeframes"][Timeframe.M5]["provider"] == "ig"
    assert status["usable_for_analysis"] is True


def test_xag_plan_restriction_with_valid_fallback_is_finally_usable(monkeypatch):
    import market_analyst.provider_router as module

    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    router = HybridMarketDataProvider(
        _TD(restricted={"XAG/USD"}), _Yahoo(_all_series("XAG/USD")), _IG(),
    )
    status = _load_all(router, "XAG/USD")
    assert status["usable_for_analysis"] is True
    assert all(
        item["provider"] == "yfinance" for item in status["timeframes"].values()
    )


def test_delayed_ig_price_does_not_invalidate_external_completed_data(monkeypatch):
    import market_analyst.provider_router as module

    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    router = HybridMarketDataProvider(
        _TD(_all_series("XAU/USD")), _Yahoo(), _IG(delayed=True),
    )
    status = _load_all(router, "XAU/USD")
    assert router.ig.dealing_status("XAU/USD")["delayed_price"] is True
    assert status["usable_for_analysis"] is True
    assert status["reference"]["source"] == "5m completed close"


def test_missing_m5_remains_fail_closed(monkeypatch):
    import market_analyst.provider_router as module

    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    yahoo = _all_series("NATGAS")
    yahoo.pop(("NATGAS", Timeframe.M5))
    router = HybridMarketDataProvider(
        _TD(), _Yahoo(yahoo, unavailable={("NATGAS", Timeframe.M5)}), _IG(circuit=True),
    )
    router.begin_scan("no-m5")
    for timeframe in COMMODITY_TIMEFRAMES:
        if timeframe == Timeframe.M5:
            with pytest.raises(MarketDataUnavailable):
                router.get_completed_candles("NATGAS", timeframe, 260)
        else:
            router.get_completed_candles(
                "NATGAS", timeframe, 260,
                minimum_refresh_seconds=LIMITS[timeframe],
            )
    status = next(item for item in router.commodity_data_status() if item["symbol"] == "NATGAS")
    assert status["usable_for_analysis"] is False
    assert "5m" in status["missing_timeframes"]


def test_noncommodity_route_is_unchanged():
    td, yahoo = _TD(), _Yahoo({("EUR/USD", Timeframe.H1): _series(Timeframe.H1)})
    router = HybridMarketDataProvider(td, yahoo, _IG())
    assert router.get_completed_candles("EUR/USD", Timeframe.H1, 260)
    assert td.calls == []
    assert yahoo.calls == [("EUR/USD", Timeframe.H1, 260)]
