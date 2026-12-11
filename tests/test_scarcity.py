from datetime import UTC, datetime, timedelta
import sqlite3
from types import SimpleNamespace

from market_analyst.market_groups import refresh_scan_order
from market_analyst.models import Candle
from market_analyst.scarcity import confirmed_retest_checks, earlier_chase_skips, repair_streaks

NOW = datetime(2026, 12, 11, 5, tzinfo=UTC)
STEP = timedelta(minutes=5)


def test_repair_prefers_repeated_open_misses_and_keeps_other_symbols(tmp_path, monkeypatch):
    monkeypatch.setenv("V3_INSTRUMENT_STRATEGIES_ENABLED", "true")
    path = tmp_path / "availability.sqlite3"
    s = int(NOW.timestamp())
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE scan_availability(stamp,symbol,sample)")
        for minutes, gbp, closed, stale in ((15,"MISSED","MISSED","MISSED"),
                                          (10,"MISSED","MISSED","MISSED"),
                                          (5,"MISSED","CLOSED",None)):
            rows = (("GBP/USD",gbp),("EUR/USD",closed),("USD/JPY",stale))
            db.executemany("INSERT INTO scan_availability VALUES(?,?,?)",
                           [(s-minutes*60, symbol, state) for symbol,state in rows if state])
    p = SimpleNamespace(analysis_split=SimpleNamespace(path=path))
    priority = repair_streaks(p, NOW)
    assert priority == {"GBP/USD":3}
    profiles = [SimpleNamespace(symbol=s) for s in ("EUR/USD","GBP/USD","USD/JPY","XAU/USD","NATGAS")]
    ordered = refresh_scan_order(profiles, NOW, repair_priority=priority)
    assert ordered[0].symbol == "GBP/USD"
    assert {x.symbol for x in ordered} == {x.symbol for x in profiles}
    assert repair_streaks(p, NOW + timedelta(hours=1)) == {}


def test_retest_requires_prior_observed_non_entry_and_first_closed_touch():
    stamp = NOW - 2*STEP
    with sqlite3.connect(":memory:") as db:
        db.execute("CREATE TABLE entry_observations(policy,symbol,candle_at,at,decision,opened,blockers)")
        db.execute("INSERT INTO entry_observations VALUES('baseline','EUR/USD',?,?,'WAIT',0,?)",
                   (stamp.isoformat(), (stamp + STEP).isoformat(), '["STRATEGY_EXPANSION_OR_CHASE"]'))
        db.execute("INSERT INTO entry_observations VALUES('baseline','EUR/USD',?,?,'WAIT',0,?)",
                   ((stamp - STEP).isoformat(), (NOW + STEP).isoformat(), '["STRATEGY_EXPANSION_OR_CHASE"]'))
        skips = earlier_chase_skips(db, "EUR/USD", NOW)
    assert skips == {stamp.isoformat()}
    bars = [Candle(stamp,99.8,102,99.5,101.2),
            Candle(stamp+STEP,101,102,100.4,101.3),
            Candle(NOW,101,102,99.8,101.8)]
    assert all(confirmed_retest_checks(bars, 0, 1, 100, None, skips).values())
    assert not confirmed_retest_checks(bars, 0, 1, 100, None, frozenset())["prior_baseline_chase_skip"]
    bars[1] = Candle(stamp+STEP,101,102,99.9,101.3)
    assert not confirmed_retest_checks(bars, 0, 1, 100, None, skips)["fresh_exact_retest"]


def test_no_index_breakout_while_opening_range_is_still_forming():
    bars = [Candle(NOW-STEP,99.8,102,99.5,101.2), Candle(NOW,101,102,99.8,101.8)]
    opening = {"session_start": (NOW-timedelta(minutes=20)).isoformat()}
    assert not confirmed_retest_checks(bars,0,1,100,opening,{bars[0].timestamp.isoformat()})["breakout_after_range"]
