"""Exercise real FX prewarm ordering, cache validation and IG cap without HTTP."""
from datetime import UTC, datetime, timedelta
import sqlite3
from types import SimpleNamespace

import pytest

from market_analyst.analysis_split import QuotaAnalysisSplit, CANDIDATES
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.models import Candle, Timeframe


NOW = datetime(2026, 12, 11, 10, 2, tzinfo=UTC)
TOP = NOW.replace(minute=0)
NATIVE = tuple(Candle(TOP - timedelta(hours=i), 1, 1, 1, 1) for i in range(41, 1, -1))
M5 = tuple(Candle(TOP - timedelta(minutes=5*i), 1, 1, 1, 1) for i in range(36, 0, -1))


def setup_split(tmp_path, monkeypatch, symbols, missed=(), closed=()):
    monkeypatch.setenv("PAPER_SCARCITY_EXPERIMENTS_ENABLED", "true")
    monkeypatch.setenv("V3_INSTRUMENT_STRATEGIES_ENABLED", "true")
    monkeypatch.setenv("V3_SHADOW_AGENTS_ENABLED", "true")
    monkeypatch.setenv("FINAL_AI_APPROVAL_ENABLED", "false")
    monkeypatch.setenv("COMMODITY_STORE_BACKEND", "sqlite")
    calls = []
    ig = SimpleNamespace(
        candle_store=CommodityCandleStore(database_url="", sqlite_path=tmp_path / "ig.db"),
        configured=True,
        repair_hourly_tail=lambda symbol, limit: calls.append(symbol),
        _paper_quote_cache=SimpleNamespace(quotes={
            s: {"market_status": "CLOSED" if s in closed else "TRADEABLE"} for s in symbols}),
    )
    split = object.__new__(QuotaAnalysisSplit)
    split.path = tmp_path / "split.db"
    split.active_td = set()
    split.clock = lambda: NOW
    split.parent = SimpleNamespace(ig=ig, analysis_split=split)
    cache = {}
    split.yf = SimpleNamespace(cached_candles=lambda s, tf, limit, allow_stale:
                               NATIVE if tf == Timeframe.H1 else cache.get(s, ()))
    with sqlite3.connect(split.path) as db:
        db.execute("CREATE TABLE scan_availability(stamp, symbol, sample)")
        db.executemany("INSERT INTO scan_availability VALUES(?, ?, 'MISSED')",
                       [(int(NOW.timestamp()) - delta, s) for s in missed for delta in (600, 300)])
    return split, calls, cache


@pytest.mark.parametrize("override", [None, "disable", "final_ai", "no_shadow"])
def test_promotion_precedes_actual_eight_request_cap(tmp_path, monkeypatch, override):
    symbols = sorted(CANDIDATES[:12])
    offset = int(NOW.timestamp()) // 300 * 8 % len(symbols)
    order = symbols[offset:] + symbols[:offset]
    split, calls, _ = setup_split(tmp_path, monkeypatch, symbols, missed=order[-2:])
    if override == "disable":
        monkeypatch.setenv("PAPER_SCARCITY_EXPERIMENTS_ENABLED", "false")
    if override == "final_ai":
        monkeypatch.setenv("FINAL_AI_APPROVAL_ENABLED", "true")
    if override == "no_shadow":
        monkeypatch.setenv("V3_SHADOW_AGENTS_ENABLED", "false")
    split.warm_hourly_repairs(symbols)
    assert calls == (order[:8] if override else [order[-2], *order[:7]])
    assert split.parent._forex_repairs_this_scan == 8
    split.warm_hourly_repairs(symbols)
    assert len(calls) == 8


def test_only_verified_or_complete_data_can_skip_ig(tmp_path, monkeypatch):
    symbols = CANDIDATES[:6]
    verified, closed, local, partial, wrong_price, fallback = symbols
    split, calls, cache = setup_split(tmp_path, monkeypatch, symbols, missed=symbols, closed={closed})
    split.active_td = {verified}
    split.planned = (verified, fallback)
    cache[local] = M5
    cache[partial] = M5[:-1]
    cache[wrong_price] = tuple(Candle(b.timestamp, 2, 2, 2, 2) for b in M5)
    split.warm_hourly_repairs(symbols)
    assert sorted(calls) == sorted([partial, wrong_price, fallback])
    assert split.parent._forex_repairs_this_scan == 3
