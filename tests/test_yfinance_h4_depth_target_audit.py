"""Regressions for depth-aware Yahoo H4 data and trade-plan audit telemetry."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from market_analyst.app import _data_unavailable_cause
from market_analyst.market_data import MarketDataUnavailable
from market_analyst.models import Candle, PriceZone, Timeframe
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.provider_router import (
    COMMODITY_TIMEFRAMES,
    HybridMarketDataProvider,
)
from market_analyst.trade_plan import (
    LOW_RR_REASON,
    NO_TARGET_REASON,
    build_trade_plan,
)
from market_analyst.yfinance_provider import (
    H1_FOR_H4_HISTORY,
    YFinanceProvider,
    _expected_latest_completed_candle,
)


NOW = datetime(2026, 8, 21, 12, 5, tzinfo=UTC)


class _FrozenDateTimeMeta(type):
    def __instancecheck__(cls, instance):
        return isinstance(instance, datetime)


class _FrozenDateTime(datetime, metaclass=_FrozenDateTimeMeta):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def _yahoo_frame(
    interval: str, *, include_current: bool = True, now: datetime = NOW,
) -> pd.DataFrame:
    intraday_seconds = {
        "1h": 3600, "15m": 900, "5m": 300,
    }
    intraday_end = {
        interval: datetime.fromtimestamp(
            (int(now.timestamp()) // seconds) * seconds, UTC,
        )
        for interval, seconds in intraday_seconds.items()
    }
    specs = {
        "1h": ("h", 2_101, intraday_end["1h"]),
        "15m": ("15min", 701, intraday_end["15m"]),
        "5m": ("5min", 701, intraday_end["5m"]),
        "1d": ("D", 401, now.replace(hour=0, minute=0, second=0, microsecond=0)),
        "1wk": (
            "7D",
            401,
            (now - timedelta(days=now.weekday())).replace(
                hour=0, minute=0, second=0, microsecond=0,
            ),
        ),
    }
    frequency, count, end = specs[interval]
    index = pd.date_range(end=end, periods=count, freq=frequency, tz="UTC")
    if not include_current:
        index = index[:-1]
    values = pd.Series(range(len(index)), index=index, dtype=float)
    base = 100.0 + values * 0.001
    return pd.DataFrame({
        "Open": base,
        "High": base + 0.2,
        "Low": base - 0.2,
        "Close": base + 0.05,
        "Volume": 10.0,
    }, index=index)


class _MutableDateTime(datetime, metaclass=_FrozenDateTimeMeta):
    current = datetime(2026, 8, 21, 8, 5, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def _provider(tmp_path, monkeypatch):
    import market_analyst.yfinance_provider as module

    monkeypatch.setattr(module, "datetime", _FrozenDateTime)
    provider = YFinanceProvider(cache_path=tmp_path / "yf.sqlite3")
    calls: list[tuple[str, str, str]] = []

    def download(ticker, interval, period):
        calls.append((ticker, interval, period))
        return _yahoo_frame(interval)

    provider._download = download
    return provider, calls


@pytest.mark.parametrize("symbol", ("BRENT", "NATGAS"))
def test_shallow_h1_success_does_not_block_deeper_h4_fetch(
    symbol, tmp_path, monkeypatch, caplog,
):
    provider, calls = _provider(tmp_path, monkeypatch)

    shallow = provider.get_completed_candles(symbol, Timeframe.H1, 260)
    with caplog.at_level(logging.INFO, logger="market_analyst.yfinance"):
        h4 = provider.get_completed_candles(symbol, Timeframe.H4, 260)

    assert len(shallow) == 260
    assert len(h4) == 260
    assert len(calls) == 2
    assert calls[0][1] == calls[1][1] == "1h"
    assert provider.scan_metrics()["downloads"] == 2
    assert "action=DEEPER_FETCH" in caplog.text
    assert "reason=SUCCESS" not in caplog.text
    assert all(item.timestamp.tzinfo is not None for item in h4)
    assert list(h4) == sorted(h4, key=lambda item: item.timestamp)
    assert len({item.timestamp for item in h4}) == len(h4)
    assert shallow[-1].timestamp == _expected_latest_completed_candle(
        symbol, Timeframe.H1, NOW,
    )
    assert h4[-1].timestamp == _expected_latest_completed_candle(
        symbol, Timeframe.H4, NOW,
    )


def test_h4_first_then_shallow_h1_reuses_depth_aware_cache(tmp_path, monkeypatch):
    provider, calls = _provider(tmp_path, monkeypatch)

    h4 = provider.get_completed_candles("BRENT", Timeframe.H4, 260)
    h1 = provider.get_completed_candles("BRENT", Timeframe.H1, 260)

    assert len(h4) == len(h1) == 260
    assert len(calls) == 1
    assert calls[0][1] == "1h"


def test_fresh_deep_h1_cache_serves_tail_limited_shallow_request(
    tmp_path, monkeypatch,
):
    provider, calls = _provider(tmp_path, monkeypatch)

    deep = provider.get_completed_candles(
        "NATGAS", Timeframe.H1, H1_FOR_H4_HISTORY,
    )
    shallow = provider.get_completed_candles("NATGAS", Timeframe.H1, 260)

    assert len(deep) == H1_FOR_H4_HISTORY
    assert shallow == deep[-260:]
    assert len(calls) == 1
    timestamps = [item.timestamp for item in shallow]
    assert timestamps == sorted(timestamps)
    assert len(timestamps) == len(set(timestamps))


def test_failed_depth_upgrade_is_fail_closed_with_truthful_reason(
    tmp_path, monkeypatch,
):
    provider, calls = _provider(tmp_path, monkeypatch)
    original_download = provider._download

    def download(ticker, interval, period):
        if calls:
            raise RuntimeError("Yahoo transport unavailable")
        return original_download(ticker, interval, period)

    provider._download = download
    assert len(provider.get_completed_candles("BRENT", Timeframe.H1, 260)) == 260

    with pytest.raises(MarketDataUnavailable) as caught:
        provider.get_completed_candles("BRENT", Timeframe.H4, 260)

    message = str(caught.value)
    assert "reason=UNAVAILABLE" in message
    assert "reason=SUCCESS" not in message
    assert _data_unavailable_cause(caught.value) == "YFINANCE_NETWORK_UNAVAILABLE"


def test_insufficient_completed_h1_depth_has_explicit_terminal_reason(
    tmp_path, monkeypatch,
):
    provider, _ = _provider(tmp_path, monkeypatch)
    provider._download = lambda *_args: _yahoo_frame("1h").tail(251)

    with pytest.raises(MarketDataUnavailable) as caught:
        provider.get_completed_candles("BRENT", Timeframe.H4, 260)

    assert "reason=INSUFFICIENT_COMPLETED_H1_ROWS_FOR_H4" in str(caught.value)
    assert _data_unavailable_cause(caught.value) == "YFINANCE_H1_DEPTH_INSUFFICIENT"


def test_insufficient_valid_h4_resample_has_explicit_terminal_reason(
    tmp_path, monkeypatch,
):
    provider, _ = _provider(tmp_path, monkeypatch)
    provider._download = lambda *_args: _yahoo_frame("1h").tail(301)

    with pytest.raises(MarketDataUnavailable) as caught:
        provider.get_completed_candles("NATGAS", Timeframe.H4, 260)

    assert "reason=H4_RESAMPLE_INSUFFICIENT_VALID_CANDLES" in str(caught.value)
    assert _data_unavailable_cause(caught.value) == "YFINANCE_H4_RESAMPLE_INSUFFICIENT"


@pytest.mark.parametrize("symbol", ("BRENT", "NATGAS"))
def test_two_scan_shallow_success_never_authorizes_stale_deep_h1(
    symbol, tmp_path, monkeypatch, caplog,
):
    import market_analyst.yfinance_provider as module

    t0 = datetime(2026, 8, 21, 8, 5, tzinfo=UTC)
    t1 = t0 + timedelta(hours=5)
    _MutableDateTime.current = t0
    monkeypatch.setattr(module, "datetime", _MutableDateTime)
    provider = YFinanceProvider(cache_path=tmp_path / f"{symbol}.sqlite3")
    calls = []
    provider._download = lambda ticker, interval, period: (
        calls.append((ticker, interval, period, _MutableDateTime.current))
        or _yahoo_frame(interval, now=_MutableDateTime.current)
    )

    old_deep = provider.get_completed_candles(
        symbol, Timeframe.H1, H1_FOR_H4_HISTORY,
    )
    assert old_deep[-1].timestamp == datetime(2026, 8, 21, 7, tzinfo=UTC)

    _MutableDateTime.current = t1
    provider.reset_scan_metrics()
    assert provider.cached_candles(
        symbol, Timeframe.H1, H1_FOR_H4_HISTORY, allow_stale=False,
    ) is None
    shallow = provider.get_completed_candles(symbol, Timeframe.H1, 260)
    with caplog.at_level(logging.INFO, logger="market_analyst.yfinance"):
        h4 = provider.get_completed_candles(symbol, Timeframe.H4, 260)

    expected_h4 = datetime(2026, 8, 21, 8, tzinfo=UTC)
    assert shallow[-1].timestamp == datetime(2026, 8, 21, 12, tzinfo=UTC)
    assert len(h4) == 260
    assert h4[-1].timestamp == expected_h4
    assert h4[-1].timestamp > datetime(2026, 8, 21, 4, tzinfo=UTC)
    assert len(calls) == 3
    assert calls[-1][3] == t1
    assert "reason=SUCCESS" not in caplog.text
    freshness = provider.freshness_metadata(symbol, Timeframe.H4, 260)
    assert freshness["data_fresh"] is True


def test_cache_selection_prefers_newer_fresh_deep_superset(
    tmp_path, monkeypatch,
):
    import market_analyst.yfinance_provider as module

    t0 = datetime(2026, 8, 21, 8, 5, tzinfo=UTC)
    t1 = t0 + timedelta(hours=5)
    _MutableDateTime.current = t0
    monkeypatch.setattr(module, "datetime", _MutableDateTime)
    provider = YFinanceProvider(cache_path=tmp_path / "freshest.sqlite3")
    calls = []
    provider._download = lambda ticker, interval, period: (
        calls.append((ticker, interval, period, _MutableDateTime.current))
        or _yahoo_frame(interval, now=_MutableDateTime.current)
    )

    provider.get_completed_candles("BRENT", Timeframe.H1, 400)
    _MutableDateTime.current = t1
    provider.reset_scan_metrics()
    provider.get_completed_candles(
        "BRENT", Timeframe.H1, H1_FOR_H4_HISTORY,
    )
    provider.reset_scan_metrics()
    shallow = provider.get_completed_candles("BRENT", Timeframe.H1, 260)

    assert len(calls) == 2
    assert shallow[-1].timestamp == datetime(2026, 8, 21, 12, tzinfo=UTC)


def test_fresh_shallow_cache_does_not_promote_old_stale_deep_cache(
    tmp_path, monkeypatch,
):
    import market_analyst.yfinance_provider as module

    t0 = datetime(2026, 8, 21, 8, 5, tzinfo=UTC)
    t1 = t0 + timedelta(hours=5)
    _MutableDateTime.current = t0
    monkeypatch.setattr(module, "datetime", _MutableDateTime)
    provider = YFinanceProvider(cache_path=tmp_path / "depth.sqlite3")
    calls = []
    provider._download = lambda ticker, interval, period: (
        calls.append((ticker, interval, period, _MutableDateTime.current))
        or _yahoo_frame(interval, now=_MutableDateTime.current)
    )

    provider.get_completed_candles(
        "NATGAS", Timeframe.H1, H1_FOR_H4_HISTORY,
    )
    _MutableDateTime.current = t1
    provider.reset_scan_metrics()
    shallow = provider.get_completed_candles("NATGAS", Timeframe.H1, 400)
    provider.reset_scan_metrics()
    deep = provider.get_completed_candles(
        "NATGAS", Timeframe.H1, H1_FOR_H4_HISTORY,
    )

    assert shallow[-1].timestamp == deep[-1].timestamp
    assert deep[-1].timestamp == datetime(2026, 8, 21, 12, tzinfo=UTC)
    assert len(calls) == 3


class _Store:
    def __init__(self, values):
        self.values = values

    def completed_candles(self, symbol, timeframe, limit, **_kwargs):
        if "IG_STREAM" not in set(_kwargs.get("sources", ())):
            return ()
        return tuple(self.values.get((symbol, timeframe), ())[-limit:])


class _CircuitIG:
    configured = False
    authenticated = False

    def __init__(self, values):
        self.candle_store = _Store(values)

    def get_completed_candles(self, *_args, **_kwargs):
        raise MarketDataUnavailable("IG_HISTORICAL_UNAVAILABLE")


class _RestrictedTD:
    def __init__(self, restricted=()):
        self.restricted = set(restricted)

    def plan_restriction_active(self, symbol):
        return symbol in self.restricted

    def log_plan_restriction_skip(self, *_args):
        return None

    def get_completed_candles(self, *_args, **_kwargs):
        raise MarketDataUnavailable("TWELVEDATA_PLAN_RESTRICTION")


def _completed_m5(symbol: str, *, now: datetime = NOW) -> tuple[Candle, ...]:
    latest = _expected_latest_completed_candle(symbol, Timeframe.M5, now)
    return tuple(
        Candle(
            latest - timedelta(minutes=5 * (259 - index)),
            100 + index * 0.01,
            100.2 + index * 0.01,
            99.8 + index * 0.01,
            100.05 + index * 0.01,
            10,
        )
        for index in range(260)
    )


@pytest.mark.parametrize(
    ("symbol", "restricted"),
    (
        ("XAU/USD", ("XAU/USD",)),
        ("XAG/USD", ("XAG/USD",)),
        ("WTI", ("WTI",)),
        ("BRENT", ("XBR/USD",)),
        ("NATGAS", ()),
    ),
)
def test_real_router_yahoo_h4_resample_preserves_persistent_ig_m5_readiness(
    symbol, restricted, tmp_path, monkeypatch,
):
    import market_analyst.provider_router as router_module
    import market_analyst.yfinance_provider as yahoo_module

    monkeypatch.setattr(yahoo_module, "datetime", _FrozenDateTime)
    monkeypatch.setattr(router_module._market_data, "datetime", _FrozenDateTime)
    yahoo = YFinanceProvider(cache_path=tmp_path / f"{symbol.replace('/', '_')}.sqlite3")
    downloads = []
    yahoo._download = lambda ticker, interval, period: (
        downloads.append((ticker, interval, period)) or _yahoo_frame(interval)
    )
    ig = _CircuitIG({(symbol, Timeframe.M5): _completed_m5(symbol)})
    router = HybridMarketDataProvider(_RestrictedTD(restricted), yahoo, ig)
    router.begin_scan(f"depth-{symbol}")

    for timeframe in COMMODITY_TIMEFRAMES:
        assert len(router.get_completed_candles(symbol, timeframe, 260)) == 260
    status = next(
        item for item in router.commodity_data_status()
        if item["symbol"] == symbol
    )

    assert status["usable_for_analysis"] is True
    assert status["missing_timeframes"] == ()
    assert status["reference_ready"] is True
    assert status["timeframes"][Timeframe.H4]["display_provider"] == "yfinance_resampled"
    assert status["timeframes"][Timeframe.M5]["selection_reason"] == "PERSISTED_IG_M5"
    assert not any(interval == "5m" for _, interval, _ in downloads)


@pytest.mark.parametrize(
    ("symbol", "restricted"),
    (("BRENT", ("XBR/USD",)), ("NATGAS", ())),
)
def test_two_scan_stale_depth_fix_reaches_real_hybrid_final_readiness(
    symbol, restricted, tmp_path, monkeypatch,
):
    import market_analyst.provider_router as router_module
    import market_analyst.yfinance_provider as yahoo_module

    t0 = datetime(2026, 8, 21, 8, 5, tzinfo=UTC)
    t1 = t0 + timedelta(hours=5)
    _MutableDateTime.current = t0
    monkeypatch.setattr(yahoo_module, "datetime", _MutableDateTime)
    monkeypatch.setattr(router_module._market_data, "datetime", _MutableDateTime)
    yahoo = YFinanceProvider(cache_path=tmp_path / f"router-{symbol}.sqlite3")
    downloads = []
    yahoo._download = lambda ticker, interval, period: (
        downloads.append((ticker, interval, period, _MutableDateTime.current))
        or _yahoo_frame(interval, now=_MutableDateTime.current)
    )
    yahoo.get_completed_candles(symbol, Timeframe.H1, H1_FOR_H4_HISTORY)

    _MutableDateTime.current = t1
    yahoo.reset_scan_metrics()
    ig = _CircuitIG({(symbol, Timeframe.M5): _completed_m5(symbol, now=t1)})
    router = HybridMarketDataProvider(_RestrictedTD(restricted), yahoo, ig)
    router.begin_scan(f"stale-depth-{symbol}")
    assert len(router.get_completed_candles(symbol, Timeframe.H1, 260)) == 260
    h4 = router.get_completed_candles(symbol, Timeframe.H4, 260)
    for timeframe in (
        Timeframe.WEEKLY, Timeframe.DAILY, Timeframe.M15, Timeframe.M5,
    ):
        assert len(router.get_completed_candles(symbol, timeframe, 260)) == 260
    status = next(
        item for item in router.commodity_data_status()
        if item["symbol"] == symbol
    )

    assert len(h4) == 260
    assert h4[-1].timestamp == datetime(2026, 8, 21, 8, tzinfo=UTC)
    assert sum(interval == "1h" for _, interval, _, _ in downloads) == 3
    assert status["usable_for_analysis"] is True
    assert status["missing_timeframes"] == ()
    assert status["timeframes"][Timeframe.H4]["display_provider"] == "yfinance_resampled"
    assert status["timeframes"][Timeframe.M5]["provider"] == "ig"
    assert status["timeframes"][Timeframe.M5]["selection_reason"] == "PERSISTED_IG_M5"


def _zone(label, lower, upper, timeframe, kind, strength=70):
    return PriceZone(label, lower, upper, timeframe, kind, strength, "test")


def test_low_rr_target_audit_exposes_candidates_without_changing_block(caplog):
    entry = (_zone("M15 destek", 98.8, 99.3, Timeframe.M15, "support"),)
    targets = (
        _zone("M5 mikro direnç", 101.0, 101.2, Timeframe.M5, "resistance", 55),
        _zone("M15 örtüşen direnç", 101.05, 101.3, Timeframe.M15, "resistance", 80),
        _zone("H1 direnç", 103.0, 103.4, Timeframe.H1, "resistance", 75),
    )

    with caplog.at_level(logging.INFO, logger="market_analyst.trade_plan"):
        idea, validation = build_trade_plan(
            direction=TrendDirection.BULLISH,
            reference_price=100,
            reference_price_source="M5 kapanmış mum",
            entry_zones=entry,
            target_zones=targets,
            setup_atr=1,
            minimum_rr=1.5,
            audit_symbol="AUD/NZD",
        )

    assert idea is None
    assert validation.problems == (LOW_RR_REASON,)
    expected_rr = 1.05 / 1.4
    assert validation.tp_rr_values == pytest.approx((expected_rr,))
    assert caplog.text.count("TARGET_CANDIDATE_AUDIT") == 3
    assert "symbol=AUD/NZD" in caplog.text
    assert "timeframe=5m" in caplog.text
    assert "timeframe=15m" in caplog.text
    assert "timeframe=1h" in caplog.text
    assert "strength=80" in caplog.text
    assert "distance_atr=" in caplog.text
    assert "candidate_rr=" in caplog.text
    assert "selected=true" in caplog.text
    assert "deduplicated=true" in caplog.text
    assert "result=MIN_RR_BLOCK" in caplog.text
    summary_rr = re.search(
        r"TARGET_SELECTION_SUMMARY .* selected_rr=([0-9.]+)", caplog.text,
    )
    assert summary_rr is not None
    assert float(summary_rr.group(1)) == pytest.approx(expected_rr)


def test_no_target_remains_invalid_and_emits_no_target_summary(caplog):
    with caplog.at_level(logging.INFO, logger="market_analyst.trade_plan"):
        idea, validation = build_trade_plan(
            direction=TrendDirection.BULLISH,
            reference_price=100,
            reference_price_source="M5 kapanmış mum",
            entry_zones=(
                _zone("M15 destek", 98.8, 99.3, Timeframe.M15, "support"),
            ),
            target_zones=(
                _zone("H1 destek", 97, 98, Timeframe.H1, "support"),
            ),
            setup_atr=1,
            minimum_rr=1.5,
            audit_symbol="CAD/JPY",
        )

    assert idea is None
    assert validation.problems == (NO_TARGET_REASON,)
    assert "TARGET_SELECTION_SUMMARY" in caplog.text
    assert "symbol=CAD/JPY" in caplog.text
    assert "result=NO_TARGET" in caplog.text
    assert f"reason={NO_TARGET_REASON}" in caplog.text


def test_valid_plan_levels_and_rr_are_unchanged_while_audit_passes(caplog):
    with caplog.at_level(logging.INFO, logger="market_analyst.trade_plan"):
        idea, validation = build_trade_plan(
            direction=TrendDirection.BULLISH,
            reference_price=100,
            reference_price_source="M5 kapanmış mum",
            entry_zones=(
                _zone("M15 destek", 98.8, 99.3, Timeframe.M15, "support"),
            ),
            target_zones=(
                _zone("M15 direnç", 102.5, 103, Timeframe.M15, "resistance"),
                _zone("H1 direnç", 104, 104.5, Timeframe.H1, "resistance"),
            ),
            setup_atr=1,
            minimum_rr=1.5,
            audit_symbol="GBP/JPY",
        )

    assert validation.is_valid is True
    assert idea is not None
    assert idea.invalidation == pytest.approx(98.6)
    assert idea.targets == pytest.approx((102.5, 104.0))
    assert validation.tp_rr_values == pytest.approx((2.5 / 1.4, 4.0 / 1.4))
    assert "result=PASS" in caplog.text
    assert "reason=TARGET_VALIDATED" in caplog.text
