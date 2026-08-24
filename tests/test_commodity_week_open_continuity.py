"""Production-shaped commodity week-open, delta-merge and M5 routing tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.ig_provider import IGMarketDataProvider
from market_analyst.market_data import MarketDataUnavailable
from market_analyst.models import Candle, Timeframe
from market_analyst.provider_router import (
    COMMODITY_TIMEFRAMES, HybridMarketDataProvider,
)
from market_analyst.yfinance_provider import YFinanceProvider


MONDAY = datetime(2026, 8, 24, 0, 23, tzinfo=UTC)
REOPEN = datetime(2026, 8, 23, 22, 0, tzinfo=UTC)
FRIDAY_H4 = datetime(2026, 8, 21, 20, 0, tzinfo=UTC)


class _FrozenDateTime(datetime):
    current = MONDAY

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


def _candles(timeframe: Timeframe, latest: datetime, count: int = 260, base=100):
    step = timedelta(seconds=YFinanceProvider.SECONDS[timeframe])
    return tuple(
        Candle(
            latest - step * (count - index - 1),
            base + index * .01, base + index * .01 + .2,
            base + index * .01 - .2, base + index * .01 + .05,
        )
        for index in range(count)
    )


def _week_open_values(symbol: str, *, h4_latest=FRIDAY_H4):
    latest = {
        Timeframe.WEEKLY: datetime(2026, 8, 17, tzinfo=UTC),
        # Keep non-H4 inputs independently valid so this fixture isolates the
        # week-open H4 continuity decision.
        Timeframe.DAILY: datetime(2026, 8, 23, 0, tzinfo=UTC),
        Timeframe.H4: h4_latest,
        Timeframe.H1: datetime(2026, 8, 23, 23, tzinfo=UTC),
        Timeframe.M15: datetime(2026, 8, 24, 0, 0, tzinfo=UTC),
        Timeframe.M5: datetime(2026, 8, 24, 0, 15, tzinfo=UTC),
    }
    return {(symbol, tf): _candles(tf, latest[tf]) for tf in COMMODITY_TIMEFRAMES}


class _TDUnavailable:
    def plan_restriction_active(self, _symbol):
        return True

    def log_plan_restriction_skip(self, *_args):
        return None

    def get_completed_candles(self, *_args, **_kwargs):
        raise MarketDataUnavailable("TWELVEDATA_PLAN_RESTRICTION")


class _TDValues(_TDUnavailable):
    def __init__(self, values):
        self.values = values
        self.calls = []

    def plan_restriction_active(self, _symbol):
        return False

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        values = self.values.get((symbol, timeframe))
        if values is None:
            raise MarketDataUnavailable("TWELVEDATA_UNAVAILABLE")
        return values[-limit:]


class _YahooUnavailable:
    def get_completed_candles(self, *_args, **_kwargs):
        raise MarketDataUnavailable("YFINANCE_UNAVAILABLE")


class _IGValues:
    configured = False
    authenticated = False

    def __init__(self, store, values):
        self.candle_store = store
        self.values = values
        self.historical_calls = []

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.historical_calls.append((symbol, timeframe, limit))
        values = self.values.get((symbol, timeframe))
        if values is None:
            raise MarketDataUnavailable("IG_UNAVAILABLE")
        return values[-limit:]


def _router(tmp_path, symbol, values, td=None):
    store = CommodityCandleStore(
        database_url="", sqlite_path=tmp_path / f"{symbol.replace('/', '_')}.sqlite3",
    )
    store.upsert(
        symbol, Timeframe.M5, values[(symbol, Timeframe.M5)],
        source="IG_STREAM",
    )
    ig = _IGValues(store, values)
    return HybridMarketDataProvider(td or _TDUnavailable(), _YahooUnavailable(), ig), ig


COMMODITIES = ("XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS")


def _load_full_snapshot(router, symbol):
    results = {}
    # Match build_provider_snapshot's live scan order: intraday evidence is
    # intentionally available before H4 week-open continuity is audited.
    for timeframe in (
        Timeframe.M5,
        Timeframe.M15,
        Timeframe.H1,
        Timeframe.H4,
        Timeframe.DAILY,
        Timeframe.WEEKLY,
    ):
        results[timeframe] = router.get_completed_candles(
            symbol, timeframe, 260,
        )
    return results


@pytest.mark.parametrize("symbol", COMMODITIES)
@pytest.mark.parametrize(
    "now,h1_latest,m5_latest,aligned_h1_count",
    (
        (MONDAY, datetime(2026, 8, 23, 23, tzinfo=UTC),
         datetime(2026, 8, 24, 0, 15, tzinfo=UTC), 0),
        (datetime(2026, 8, 24, 2, 23, tzinfo=UTC),
         datetime(2026, 8, 24, 1, tzinfo=UTC),
         datetime(2026, 8, 24, 2, 15, tzinfo=UTC), 2),
        (datetime(2026, 8, 24, 3, 59, tzinfo=UTC),
         datetime(2026, 8, 24, 2, tzinfo=UTC),
         datetime(2026, 8, 24, 3, 50, tzinfo=UTC), 3),
    ),
)
def test_week_open_grace_uses_first_full_aligned_h4_bucket(
    symbol, now, h1_latest, m5_latest, aligned_h1_count,
    tmp_path, monkeypatch, caplog,
):
    import market_analyst.provider_router as module

    _FrozenDateTime.current = now
    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    values = _week_open_values(symbol)
    values[(symbol, Timeframe.H1)] = _candles(Timeframe.H1, h1_latest)
    values[(symbol, Timeframe.M5)] = _candles(Timeframe.M5, m5_latest)
    m15_seconds = YFinanceProvider.SECONDS[Timeframe.M15]
    m15_latest = datetime.fromtimestamp(
        (int(now.timestamp()) // m15_seconds) * m15_seconds - m15_seconds,
        UTC,
    )
    values[(symbol, Timeframe.M15)] = _candles(Timeframe.M15, m15_latest)
    router, _ = _router(tmp_path, symbol, values)
    router.begin_scan(f"week-open-{symbol}")
    with caplog.at_level("INFO", logger="market_analyst.provider_router"):
        results = _load_full_snapshot(router, symbol)
        status = next(
            item for item in router.commodity_data_status()
            if item["symbol"] == symbol
        )

    assert len(results[Timeframe.H4]) == 260
    assert results[Timeframe.H4][-1].timestamp == FRIDAY_H4
    assert status["usable_for_analysis"] is True
    assert status["missing_timeframes"] == ()
    assert status["stale_timeframes"] == ()
    assert status["reference_ready"] is True
    assert status["timeframes"][Timeframe.H4]["reason"] == "WEEK_OPEN_H4_GRACE"
    assert "first_full_h4_open=2026-08-24T00:00:00+00:00" in caplog.text
    assert f"completed_post_open_h1={aligned_h1_count}" in caplog.text
    assert "grace_active=true | reason=WEEK_OPEN_H4_GRACE" in caplog.text


@pytest.mark.parametrize("symbol", COMMODITIES)
def test_first_valid_post_open_h4_ends_grace(
    symbol, tmp_path, monkeypatch, caplog,
):
    import market_analyst.provider_router as module

    _FrozenDateTime.current = datetime(2026, 8, 24, 4, 23, tzinfo=UTC)
    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    values = _week_open_values(
        symbol, h4_latest=datetime(2026, 8, 24, 0, 0, tzinfo=UTC),
    )
    values[(symbol, Timeframe.H1)] = _candles(
        Timeframe.H1, datetime(2026, 8, 24, 3, 0, tzinfo=UTC),
    )
    values[(symbol, Timeframe.M5)] = _candles(
        Timeframe.M5, datetime(2026, 8, 24, 4, 15, tzinfo=UTC),
    )
    router, _ = _router(tmp_path, symbol, values)
    router.begin_scan("post-open-h4")
    with caplog.at_level("INFO", logger="market_analyst.provider_router"):
        for timeframe in (Timeframe.M5, Timeframe.H1, Timeframe.H4):
            result = router.get_completed_candles(symbol, timeframe, 260)
    assert result[-1].timestamp == datetime(2026, 8, 24, 0, 0, tzinfo=UTC)
    assert "grace_active=false | reason=POST_OPEN_H4_AVAILABLE" in caplog.text


@pytest.mark.parametrize(
    "now,m5_latest,expected,reason",
    (
        (datetime(2026, 8, 24, 4, 23, tzinfo=UTC),
         datetime(2026, 8, 24, 4, 15, tzinfo=UTC), True,
         "WEEK_OPEN_H4_GRACE"),
        (datetime(2026, 8, 24, 4, 31, tzinfo=UTC),
         datetime(2026, 8, 24, 4, 25, tzinfo=UTC), False,
         "EXPECTED_COMPLETED_CANDLE_MISSING"),
    ),
)
def test_week_open_publication_buffer_is_small_and_bounded(
    now, m5_latest, expected, reason, tmp_path, monkeypatch,
):
    import market_analyst.provider_router as module

    _FrozenDateTime.current = now
    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    symbol = "XAU/USD"
    values = _week_open_values(symbol)
    router, _ = _router(tmp_path, symbol, values)
    router.begin_scan("publication-buffer")
    router._store_scan_candles(
        symbol, Timeframe.M5, 260,
        _candles(Timeframe.M5, m5_latest), router.ig, {},
    )
    router._store_scan_candles(
        symbol, Timeframe.H1, 260,
        _candles(Timeframe.H1, datetime(2026, 8, 24, 3, tzinfo=UTC)),
        router.ig, {},
    )
    accepted, actual_reason = router._valid_commodity_history(
        symbol, Timeframe.H4, values[(symbol, Timeframe.H4)], 260,
    )
    assert accepted is expected
    assert actual_reason == reason


@pytest.mark.parametrize("symbol", COMMODITIES)
def test_midweek_stale_h4_remains_rejected(symbol, tmp_path, monkeypatch):
    import market_analyst.provider_router as module

    _FrozenDateTime.current = datetime(2026, 8, 26, 12, 23, tzinfo=UTC)
    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    values = _week_open_values(symbol, h4_latest=FRIDAY_H4)
    router, _ = _router(tmp_path, symbol, values)
    router.begin_scan("midweek-stale")
    for timeframe in (Timeframe.M5, Timeframe.H1):
        # Fresh evidence cannot turn a normal midweek stale H4 into week-open.
        now = _FrozenDateTime.current
        latest = (
            datetime(2026, 8, 26, 12, 15, tzinfo=UTC)
            if timeframe == Timeframe.M5
            else datetime(2026, 8, 26, 11, 0, tzinfo=UTC)
        )
        fresh = _candles(timeframe, latest)
        router._store_scan_candles(symbol, timeframe, 260, fresh, router.ig, {})
    accepted, reason = router._valid_commodity_history(
        symbol, Timeframe.H4, values[(symbol, Timeframe.H4)], 260,
    )
    assert accepted is False
    assert reason in {"EXPECTED_COMPLETED_CANDLE_MISSING", "CANDLE_AGE_LIMIT_EXCEEDED"}


def test_ig_delta_is_merged_and_full_canonical_history_is_returned(
    tmp_path, monkeypatch,
):
    import market_analyst.ig_provider as module

    now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    provider = IGMarketDataProvider(cache_path=tmp_path / "ig.sqlite3")
    existing = _candles(Timeframe.H4, now - timedelta(hours=12))
    provider.candle_store.upsert("BRENT", Timeframe.H4, existing, source="IG_STREAM")
    provider.discover_market = lambda _symbol: SimpleNamespace(ig_epic="EPIC.BRENT")
    provider._historical_network_permitted = lambda *_args: True
    provider._bootstrap_network_permitted = lambda *_args, **_kwargs: True
    delta_open = now - timedelta(hours=8)
    provider._request = lambda *_args, **_kwargs: {"prices": [{
        "snapshotTimeUTC": delta_open.isoformat(),
        "openPrice": {"bid": 80, "ask": 82},
        "highPrice": {"bid": 83, "ask": 85},
        "lowPrice": {"bid": 78, "ask": 80},
        "closePrice": {"bid": 81, "ask": 83},
    }]}

    result = provider.get_completed_candles("BRENT", Timeframe.H4, 260)

    assert len(result) == 260
    assert result[-1].timestamp == delta_open
    assert provider.candle_store.count("BRENT", Timeframe.H4) == 261


def test_xau_m5_selects_newer_valid_persisted_ig_without_rest(
    tmp_path, monkeypatch, caplog,
):
    import market_analyst.provider_router as module

    now = datetime(2026, 8, 24, 0, 17, tzinfo=UTC)
    _FrozenDateTime.current = now
    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    symbol = "XAU/USD"
    td_values = {(symbol, Timeframe.M5): _candles(
        Timeframe.M5, datetime(2026, 8, 23, 23, 55, tzinfo=UTC),
    )}
    ig_values = {(symbol, Timeframe.M5): _candles(
        Timeframe.M5, datetime(2026, 8, 24, 0, 10, tzinfo=UTC),
    )}
    router, ig = _router(tmp_path, symbol, ig_values, _TDValues(td_values))
    router.begin_scan("xau-freshest")
    with caplog.at_level("INFO", logger="market_analyst.provider_router"):
        result = router.get_completed_candles(
            symbol, Timeframe.M5, 260, minimum_refresh_seconds=1800,
        )

    assert len(result) == 260
    assert result[-1].timestamp == datetime(2026, 8, 24, 0, 10, tzinfo=UTC)
    assert router._commodity_tf[(symbol, Timeframe.M5)]["selection_reason"] == "PERSISTED_IG_M5"
    assert ig.historical_calls == []
    assert "selected_provider=ig" in caplog.text


def test_invalid_persisted_ig_m5_keeps_valid_twelvedata_selection(
    tmp_path, monkeypatch,
):
    import market_analyst.provider_router as module

    _FrozenDateTime.current = datetime(2026, 8, 24, 0, 17, tzinfo=UTC)
    monkeypatch.setattr(module._market_data, "datetime", _FrozenDateTime)
    symbol = "XAU/USD"
    td_values = {(symbol, Timeframe.M5): _candles(
        Timeframe.M5, datetime(2026, 8, 24, 0, 10, tzinfo=UTC),
    )}
    ig_values = {(symbol, Timeframe.M5): _candles(
        Timeframe.M5, datetime(2026, 8, 24, 0, 10, tzinfo=UTC), count=100,
    )}
    router, _ = _router(tmp_path, symbol, ig_values, _TDValues(td_values))
    router.begin_scan("xau-td-safe")
    result = router.get_completed_candles(
        symbol, Timeframe.M5, 260, minimum_refresh_seconds=1800,
    )
    assert len(result) == 260
    assert router._commodity_tf[(symbol, Timeframe.M5)]["provider"] == "twelvedata"
    assert router._commodity_tf[(symbol, Timeframe.M5)]["selection_reason"] == "TWELVEDATA_FRESH"
