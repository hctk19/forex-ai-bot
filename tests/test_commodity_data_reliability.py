"""Narrow regressions for the five-commodity scan snapshot."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from market_analyst.analyst import analyze_market
from market_analyst.app import _log_market_data_summary
from market_analyst.decision import ExecutionQuality
from market_analyst.ig_provider import IGMarketDataProvider, IGUnavailable
from market_analyst.market_data import MarketDataUnavailable
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import (
    COMMODITY_STATUS_ORDER, COMMODITY_TIMEFRAMES, HybridMarketDataProvider,
)
from market_analyst.runner import build_provider_snapshot
from market_analyst.yfinance_provider import (
    YFINANCE_COMMODITY_CATALOGUE, YFinanceProvider,
    resample_completed_candles,
)


def _latest(timeframe: Timeframe) -> datetime:
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    seconds = YFinanceProvider.SECONDS[timeframe]
    if timeframe == Timeframe.WEEKLY:
        week = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0)
        return week - timedelta(days=7)
    if timeframe == Timeframe.DAILY:
        # Synthetic fixtures model a completed series, not an exchange
        # calendar. Keep them fresh regardless of the wall-clock weekday.
        return now.replace(hour=0, minute=0) - timedelta(days=1)
    return datetime.fromtimestamp(
        (int(now.timestamp()) // seconds) * seconds - seconds, UTC,
    )


def _candles(timeframe: Timeframe, count: int = 260, base: float = 100.0):
    step = timedelta(seconds=YFinanceProvider.SECONDS[timeframe])
    latest = _latest(timeframe)
    result = []
    for index in range(count):
        timestamp = latest - step * (count - index - 1)
        price = base + index * .01
        result.append(Candle(timestamp, price, price + .2, price - .2, price + .05, 10))
    return tuple(result)


class _IGOff:
    configured = False
    authenticated = False

    def startup(self):
        return None


class _FakeTD:
    def __init__(self, *, fail=True, restricted=()):
        self.fail = fail
        self.restricted = set(restricted)
        self.calls = []
        self.http_calls = 0

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        if symbol in self.restricted:
            raise MarketDataUnavailable("TWELVEDATA_PLAN_RESTRICTION")
        self.http_calls += 1
        if self.fail:
            raise MarketDataUnavailable("TwelveData unavailable")
        return _candles(timeframe, limit)

    def plan_restriction_active(self, symbol):
        return symbol in self.restricted

    def log_plan_restriction_skip(self, *_args):
        return None


class _FakeYahoo:
    def __init__(self, *, missing=()):
        self.missing = set(missing)
        self.calls = []
        self.values = {}

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        if (symbol, timeframe) in self.missing:
            raise MarketDataUnavailable(f"Yahoo Finance returned no data for {symbol} {timeframe.value}")
        return self.values.get((symbol, timeframe), _candles(timeframe, limit))

    def cached_candles(self, symbol, timeframe, limit, **_kwargs):
        value = self.values.get((symbol, timeframe))
        return tuple(value[-limit:]) if value else None

    def prepare_m5_refresh(self, symbols, _expected, *, limit=260):
        for symbol in symbols:
            self.values[(symbol, Timeframe.M5)] = _candles(Timeframe.M5, limit, 200)
        return {"requested": tuple(symbols), "updated": tuple(symbols), "failed": ()}

    def execution_quality(self, snapshot, **_kwargs):
        tf = next(item for item in (Timeframe.M5, Timeframe.M15, Timeframe.H1) if item in snapshot.series)
        return ExecutionQuality(
            70, None, True, reference_price=snapshot.get(tf).latest.close,
            reference_price_source=f"{tf.name} completed close", provider="yfinance",
        )


def _router(yahoo=None, td=None):
    return HybridMarketDataProvider(td or _FakeTD(), yahoo or _FakeYahoo(), _IGOff())


def test_xag_yahoo_fallback_m5_is_fresh_and_usable():
    router = _router(td=_FakeTD(restricted={"XAG/USD"}))
    router.begin_scan("xag")
    candles = router.get_completed_candles("XAG/USD", Timeframe.M5, 260, minimum_refresh_seconds=600)
    item = router.commodity_data_status()[1]["timeframes"][Timeframe.M5]
    assert candles[-1].timestamp is not None
    assert item["provider"] == "yfinance"
    assert item["fresh"] is True and item["usable"] is True


def test_brent_m5_real_yahoo_series_reaches_snapshot_and_has_wider_period():
    router = _router(td=_FakeTD(restricted={"XBR/USD"}))
    router.begin_scan("brent")
    snapshot = build_provider_snapshot(
        "BRENT", router, timeframes=(Timeframe.M5,),
        refresh_seconds={Timeframe.M5: 600},
    )
    assert snapshot.get(Timeframe.M5).latest.timestamp is not None
    with TemporaryDirectory() as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        assert provider._history_period("BRENT", Timeframe.M5, 260) == "10d"
        assert YFINANCE_COMMODITY_CATALOGUE["BRENT"].ticker == "BZ=F"


def test_brent_missing_m5_is_not_synthesized_and_is_unusable():
    yahoo = _FakeYahoo(missing={("BRENT", Timeframe.M5)})
    router = _router(yahoo=yahoo, td=_FakeTD(restricted={"XBR/USD"}))
    router.begin_scan("brent-missing")
    with pytest.raises(MarketDataUnavailable):
        router.get_completed_candles("BRENT", Timeframe.M5, 260)
    item = router.commodity_data_status()[3]["timeframes"][Timeframe.M5]
    assert item["rows"] == 0 and item["usable"] is False


@pytest.mark.parametrize("symbol", ("XAU/USD", "WTI", "NATGAS"))
def test_complete_commodity_snapshot_metadata_and_scan_cache(symbol):
    yahoo = _FakeYahoo()
    td = _FakeTD(fail=True)
    router = _router(yahoo=yahoo, td=td)
    router.begin_scan(symbol)
    snapshot = build_provider_snapshot(symbol, router)
    first_calls = len(yahoo.calls) + len(td.calls)
    again = build_provider_snapshot(symbol, router)
    status = next(item for item in router.commodity_data_status() if item["symbol"] == symbol)
    assert set(snapshot.series) == set(COMMODITY_TIMEFRAMES)
    assert {
        timeframe: series.candles for timeframe, series in snapshot.series.items()
    } == {
        timeframe: series.candles for timeframe, series in again.series.items()
    }
    assert len(yahoo.calls) + len(td.calls) == first_calls
    assert status["usable_for_analysis"] is True
    assert status["timeframes"][Timeframe.H4]["resampled"] is True


def test_freshness_status_uses_central_evaluator(monkeypatch):
    import market_analyst.provider_router as module

    calls = []
    original = module.evaluate_freshness

    def observed(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "evaluate_freshness", observed)
    router = _router()
    router.begin_scan("natgas")
    build_provider_snapshot("NATGAS", router)
    router.commodity_data_status()
    assert len(calls) == 5 * 6


def test_ig_historical_open_circuit_makes_zero_http_requests(monkeypatch):
    with TemporaryDirectory() as directory:
        monkeypatch.setenv("IG_API_KEY", "key")
        monkeypatch.setenv("IG_IDENTIFIER", "id")
        monkeypatch.setenv("IG_PASSWORD", "pw")
        network = []
        provider = IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db",
            transport=lambda *_args, **_kwargs: network.append(True),
        )
        provider._historical_circuit_until = time.monotonic() + 60
        provider._historical_circuit_reason = "ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED"
        with pytest.raises(IGUnavailable):
            provider.get_completed_candles("XAU/USD", Timeframe.M5, 260)
        assert network == []
        assert provider.scan_metrics()["historical_requests"] == 0


def test_known_td_restriction_uses_yahoo_without_td_http():
    td = _FakeTD(restricted={"XBR/USD"})
    yahoo = _FakeYahoo()
    router = _router(yahoo=yahoo, td=td)
    router.begin_scan("restriction")
    router.get_completed_candles("BRENT", Timeframe.M15, 260)
    assert td.http_calls == 0
    assert yahoo.calls == [("BRENT", Timeframe.M15, 260)]


def test_h1_to_h4_safe_resampling_has_correct_ohlc():
    start = datetime(2026, 8, 17, 8, tzinfo=UTC)
    source = (
        Candle(start, 10, 12, 9, 11, 1),
        Candle(start + timedelta(hours=1), 11, 14, 10, 13, 2),
        Candle(start + timedelta(hours=2), 13, 15, 12, 14, 3),
        Candle(start + timedelta(hours=3), 14, 16, 13, 15, 4),
    )
    result = resample_completed_candles(source, Timeframe.H1, Timeframe.H4)
    assert len(result) == 1
    assert (result[0].open, result[0].high, result[0].low, result[0].close, result[0].volume) == (10, 16, 9, 15, 10)


def test_incomplete_or_gapped_resample_bucket_is_rejected():
    start = datetime(2026, 8, 17, 8, tzinfo=UTC)
    source = tuple(
        Candle(start + timedelta(hours=index), 10, 11, 9, 10, 1)
        for index in (0, 1, 3, 4)
    )
    assert resample_completed_candles(source, Timeframe.H1, Timeframe.H4) == ()


def test_m5_pre_analysis_refresh_replaces_only_commodity_m5_snapshot():
    yahoo = _FakeYahoo()
    router = _router(yahoo=yahoo)
    router.begin_scan("refresh")
    old = router.get_completed_candles("NATGAS", Timeframe.M5, 260)
    h1 = router.get_completed_candles("NATGAS", Timeframe.H1, 260)
    result = router.refresh_m5(("NATGAS",), _latest(Timeframe.M5), limit=260)
    new = router.get_completed_candles("NATGAS", Timeframe.M5, 260)
    assert "NATGAS" in result["updated"]
    assert new[-1].close != old[-1].close
    assert router.get_completed_candles("NATGAS", Timeframe.H1, 260) == h1


def test_same_candle_input_remains_deterministic_and_telemetry_is_exactly_five(caplog):
    router = _router()
    router.begin_scan("deterministic")
    first = build_provider_snapshot("NATGAS", router)
    second = build_provider_snapshot("NATGAS", router)
    assert {
        timeframe: series.candles for timeframe, series in first.series.items()
    } == {
        timeframe: series.candles for timeframe, series in second.series.items()
    }
    created_at = datetime.now(UTC)
    execution = ExecutionQuality(
        70, None, True, reference_price=first.get(Timeframe.M5).latest.close,
        reference_price_source="M5 completed close", provider="yfinance",
    )
    first_decision = analyze_market(first, created_at=created_at, execution=execution)
    second_decision = analyze_market(second, created_at=created_at, execution=execution)
    assert (
        first_decision.decision, first_decision.confidence, first_decision.summary
    ) == (
        second_decision.decision, second_decision.confidence, second_decision.summary
    )

    class StatusOnly:
        commodity_data_status = router.commodity_data_status

    with caplog.at_level(logging.INFO, logger="market_analyst"):
        _log_market_data_summary(StatusOnly())
    lines = [item.message for item in caplog.records if "COMMODITY_DATA_STATUS |" in item.message]
    assert len(lines) == len(COMMODITY_STATUS_ORDER) == 5
