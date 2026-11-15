"""Regression coverage for coherent commodity bootstrap provider selection."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import logging

import pytest

from market_analyst.market_data import MarketDataUnavailable
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.yfinance_provider import YFinanceProvider


def _latest() -> datetime:
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    return datetime.fromtimestamp((int(now.timestamp()) // 300) * 300 - 300, UTC)


def _series(*, count: int = 260, latest: datetime | None = None, base: float = 100.0):
    latest = latest or _latest()
    return tuple(
        Candle(latest - timedelta(minutes=5 * (count - index - 1)), base + index,
               base + index + 1, base + index - 1, base + index + .5)
        for index in range(count)
    )


class _Store:
    def __init__(self):
        self.values = {}
        self.upserts = []

    def completed_candles(self, symbol, timeframe, limit, *, sources):
        return tuple(self.values.get((symbol, timeframe, tuple(sources)), ())) [-limit:]

    def upsert(self, symbol, timeframe, candles, *, source):
        values = tuple(candles)
        self.values[(symbol, timeframe, (source,))] = values
        self.upserts.append((symbol, timeframe, source, values))
        return len(values)


class _TD:
    def __init__(self, values=None, *, restricted=()):
        self.values = values or {}
        self.restricted = set(restricted)
        self.calls = []

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        if symbol in self.restricted:
            raise MarketDataUnavailable("TWELVEDATA_PLAN_RESTRICTION")
        return self.values.get((symbol, timeframe), ())

    def plan_restriction_active(self, symbol):
        return symbol in self.restricted

    def log_plan_restriction_skip(self, *_args):
        return None

    def scan_metrics(self):
        return {"http_requests": len(self.calls), "cache_hits": 0, "cache_misses": 0, "429_count": 0}

    def reset_scan_metrics(self):
        return None


class _IG:
    configured = False
    authenticated = False

    def __init__(self, values=None, *, unavailable=False):
        self.values = values or {}
        self.unavailable = unavailable
        self.calls = []
        self.candle_store = _Store()

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        if self.unavailable:
            raise MarketDataUnavailable("IG_HISTORICAL_CIRCUIT_OPEN")
        return self.values.get((symbol, timeframe), ())

    def scan_metrics(self):
        return {"http_requests": 0, "cache_hits": 0, "cache_misses": 0, "reauth": 0}

    def reset_scan_metrics(self):
        return None


class _Yahoo:
    def __init__(self, values=None):
        self.values = values or {}
        self.calls = []

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        return self.values[(symbol, timeframe)]

    def scan_metrics(self):
        return {"downloads": 0, "batches": 0, "batch_size": 10, "max_workers": 5,
                "max_batch_tickers": 10, "cache_hits": 0, "cache_misses": 0,
                "raw_rows": 0, "market_missing_removed": 0, "invalid_dropped": 0,
                "repaired": 0, "cleaned_valid_rows": 0, "rows_cached": 0,
                "max_rows_cached": 0, "rows_passed_to_analyzer": 0,
                "max_rows_per_analyzer_series": 0, "cold_start_seconds": 0,
                "yfinance_weekly_seconds": 0, "yfinance_daily_seconds": 0,
                "yfinance_h1_seconds": 0, "yfinance_m15_seconds": 0,
                "yfinance_m5_seconds": 0}

    def reset_scan_metrics(self):
        return None


def _router(td, ig, yahoo):
    return HybridMarketDataProvider(td, yahoo, ig)


def test_fresh_twelvedata_is_persisted_and_skips_ig():
    td = _TD({("XAU/USD", Timeframe.M5): _series(base=10)})
    ig = _IG({("XAU/USD", Timeframe.M5): _series(base=50)})
    router = _router(td, ig, _Yahoo())

    candles = router.get_completed_candles("XAU/USD", Timeframe.M5, 260)

    assert candles[0].open == 10
    assert ig.calls == []
    assert ig.candle_store.upserts[0][2] == "TWELVEDATA"


def test_stale_twelvedata_falls_back_to_ig_without_splicing(monkeypatch):
    # This synthetic intraday scenario requires an open session. Weekend
    # routing deliberately retains the last completed series instead.
    monkeypatch.setattr("market_analyst.provider_router._yahoo_market_is_open", lambda *_: True)
    stale = _series(latest=_latest() - timedelta(hours=2), base=10)
    td = _TD({("WTI", Timeframe.M5): stale})
    ig = _IG({("WTI", Timeframe.M5): _series(base=50)})
    router = _router(td, ig, _Yahoo())

    candles = router.get_completed_candles("WTI", Timeframe.M5, 260)

    assert ig.calls == [("WTI", Timeframe.M5, 260)]
    assert all(candle.open >= 50 for candle in candles)


def test_plan_restriction_skips_twelvedata_and_continues_to_ig():
    td = _TD(restricted={"XAG/USD"})
    ig = _IG({("XAG/USD", Timeframe.M5): _series(base=20)})
    router = _router(td, ig, _Yahoo())

    assert router.get_completed_candles("XAG/USD", Timeframe.M5, 260)[0].open == 20
    assert td.calls == []
    assert len(ig.calls) == 1


def test_ig_circuit_after_twelvedata_failure_uses_yahoo():
    td = _TD({("BRENT", Timeframe.M5): ()})
    ig = _IG(unavailable=True)
    yahoo = _Yahoo({("BRENT", Timeframe.M5): _series(base=70)})
    router = _router(td, ig, yahoo)

    assert router.get_completed_candles("BRENT", Timeframe.M5, 260)[0].open == 70
    assert len(yahoo.calls) == 1


def test_incomplete_twelvedata_is_rejected_and_natgas_never_uses_fake_td_mapping():
    td = _TD({("WTI", Timeframe.M5): _series(count=40)})
    ig = _IG({("WTI", Timeframe.M5): _series(base=30), ("NATGAS", Timeframe.M5): _series(base=40)})
    router = _router(td, ig, _Yahoo())

    assert router.get_completed_candles("WTI", Timeframe.M5, 260)[0].open == 30
    assert router.get_completed_candles("NATGAS", Timeframe.M5, 260)[0].open == 40
    assert all(call[0] != "NATGAS" for call in td.calls)


def test_second_scan_reads_persisted_twelvedata_without_another_historical_call():
    td = _TD({("XAU/USD", Timeframe.M5): _series(base=10)})
    ig = _IG()
    router = _router(td, ig, _Yahoo())
    router.begin_scan("first")
    router.get_completed_candles("XAU/USD", Timeframe.M5, 260)
    router.begin_scan("second")
    router.get_completed_candles("XAU/USD", Timeframe.M5, 260)

    assert len(td.calls) == 1
    assert ig.calls == []


def test_duplicate_twelvedata_timestamps_are_rejected_before_ig_fallback():
    values = list(_series(base=10))
    values[-1] = values[-2]
    td = _TD({("WTI", Timeframe.M5): tuple(values)})
    ig = _IG({("WTI", Timeframe.M5): _series(base=50)})
    router = _router(td, ig, _Yahoo())

    candles = router.get_completed_candles("WTI", Timeframe.M5, 260)

    assert candles[0].open == 50
    assert len(ig.calls) == 1


def test_bootstrap_selection_and_canonical_telemetry_are_emitted(caplog):
    td = _TD({("XAU/USD", Timeframe.M5): _series(base=10)})
    router = _router(td, _IG(), _Yahoo())

    with caplog.at_level(logging.INFO, logger="market_analyst.provider_router"):
        router.get_completed_candles("XAU/USD", Timeframe.M5, 260)

    assert "COMMODITY_BOOTSTRAP | symbol=XAU/USD | timeframe=5m | provider=twelvedata" in caplog.text
    assert "result=SUCCESS" in caplog.text
    assert "COMMODITY_PROVIDER_SELECTION | symbol=XAU/USD | timeframe=5m" in caplog.text
    assert "COMMODITY_CANONICAL_STATUS | symbol=XAU/USD | timeframe=5m | provider=twelvedata" in caplog.text
