from datetime import UTC, datetime, timedelta
import sqlite3
from types import SimpleNamespace

import pytest

from market_analyst import v5_forward as f
from market_analyst.models import Candle, Timeframe
from market_analyst.instrument_profiles import INSTRUMENT_PROFILES

T = datetime(2026,12,22,9,0,tzinfo=UTC)
D = f.STEP


def bar(i, low=100.1, high=100.6, close=100.3):
    return Candle(timestamp=T+i*D, open=100.3, high=high, low=low, close=close)


def watch():
    return dict(signal=T.isoformat(), armed=(T+D+timedelta(seconds=1)).isoformat(),
                source="ig", side="BUY", level=100, stop=99.5, target=105)


def test_exact_retest_requires_new_bar_and_continuity():
    partial, hit = bar(1,99.9), bar(2,99.9)
    assert f.advance(watch(), [partial], T+2*D, "ig") == "WAIT"
    assert f.advance(watch(), [partial,hit], T+3*D, "ig") == "RETEST"
    assert f.advance(watch(), [hit], T+3*D, "ig") == "DATA_GAP"
    assert f.advance(watch(), [partial,hit,bar(3)], T+4*D, "ig") == "MISSED_RETEST"
    assert f.advance(watch(), [partial,hit], T+3*D, "other") == "SOURCE_CHANGED"
    assert f.advance(watch(), [bar(1,99)], T+2*D, "ig") == "INVALIDATED"
    assert f.advance(watch(), [partial,bar(2,99.8,close=99.9)], T+3*D, "ig") == "LEVEL_LOST"
    assert f.advance(watch(), [partial], T+8*D, "ig") == "EXPIRED"


def test_short_retest():
    w = dict(watch(), side="SELL", level=100.5, stop=101, target=98)
    assert f.advance(w, [bar(1),bar(2)], T+3*D, "ig") == "RETEST"


def test_all_windows_have_single_parameter():
    assert len(INSTRUMENT_PROFILES) == 48
    for p in INSTRUMENT_PROFILES.values():
        key, value = f.window(p)
        assert key in {"ema_period","breakout_bars","metals_range_bars","energy_range_bars"}
        assert 0 < value <= 48
    assert f.window(f.get_profile("WTI")) != f.window(f.get_profile("BRENT"))


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("PAPER_V52_ENABLED","true")
    monkeypatch.setenv("PAPER_V53_ENABLED","true")
    monkeypatch.setenv("V3_DEMO_EQUITY","1000")
    monkeypatch.delenv("V3_PAPER_USD_TICK_SPECS", raising=False)
    con = sqlite3.connect(":memory:")
    f.initialize(con)
    yield con
    con.close()


def quote(now):
    return dict(available=True, quote_at=now.isoformat(), ask=100.3, bid=100.29,
                spread=.01, delay_status="REALTIME")


def test_forward_retest_and_profile_are_isolated(db, monkeypatch):
    snap = SimpleNamespace(symbol="EUR/USD",series={Timeframe.M5:SimpleNamespace(provider="ig")})
    history = {Timeframe.M5:[bar(i) for i in range(-63,1)],
               Timeframe.H1:[bar(i, low=99.9, close=100+i*.001) for i in range(64)]}
    monkeypatch.setattr(f, "_validated", lambda *_:(history,None))
    monkeypatch.setattr(f.control, "observed_quote", lambda *a:{})
    def proposal(snapshot, now, *, context_parameters):
        assert context_parameters["ema_period"] == 5
        return dict(state="TRIGGERED", side="BUY", ready_at=T+3*D, evidence={},
                    atr=.5, stop=99.5, target=105)
    monkeypatch.setattr(f.control, "plan", proposal)
    skip = dict(reason="REWARD_RISK_FAILED_AT_QUOTE",
                evidence=dict(level=100, execution=dict(fill=101,stop=99.5,target=105)))
    f.evaluate(db,"a",snap,None,T+D+timedelta(seconds=1),0,skip,{})
    assert f.report(db)["watching"] == 1
    history[Timeframe.M5].extend([bar(1),bar(2,99.9)])
    now = T+3*D+timedelta(seconds=3)
    no = dict(reason="NO_TRIGGER")
    f.evaluate(db,"b",snap,None,now,0,no,quote(T+D))
    assert db.execute("SELECT COUNT(*) FROM v5_forward").fetchone()[0] == 0
    for _ in range(2):
        f.evaluate(db,"b",snap,None,now,0,no,quote(now))
    f.sync(db,"b",0,"NO_TRIGGER")
    assert f.report(db)["watching"] == 0
    assert db.execute("SELECT COUNT(*) FROM v5_forward").fetchone()[0] == 2
    f.observe(db,snap.symbol,"ig",[bar(3),bar(4,99)],T+5*D)
    for lane in (f.WATCH,f.PROFILE):
        data = f.report(db)[lane]
        assert data["all"]["n"] == data["extra"]["n"] == 1
        assert data["extra"]["total_r"] == pytest.approx(-1)
        assert data["qualified"]["n"] == 0
    f.sync(db,"b",1,"SHADOW_OPEN")
    assert f.report(db)[f.PROFILE]["extra"]["n"] == 0


def test_ambiguous_entry_bar_never_scores(db):
    draft = dict(state="TRIGGERED", side="BUY", evidence={}, stop=99.5,
                 target=105, ready_at=T, atr=.5)
    now = T+timedelta(seconds=2)
    assert f.simulate(db,f.PROFILE,"id",draft,"EUR/USD","UP","ig",quote(now),now) == "RESEARCH_OPEN"
    f.observe(db,"EUR/USD","ig",[bar(0,99)],T+D)
    data = f.report(db)[f.PROFILE]
    assert data["all"]["n"] == 0 and data["counts"]["AMBIGUOUS"] == 1


def test_telegram_window_separates_overlapping_experiments(db):
    from market_analyst.paper_report_telegram import _forward_lines
    for lane in (f.WATCH, f.PROFILE):
        draft = dict(state="TRIGGERED", side="BUY", evidence={}, stop=99.5,
                     target=105, ready_at=T, atr=.5)
        f.simulate(db,lane,"id",draft,"EUR/USD","UP","ig",quote(T),T)
    f.observe(db,"EUR/USD","ig",[bar(0,99)],T+D)
    lines = _forward_lines(db,(T.isoformat(),(T+D).isoformat()))
    assert len(lines) == 3
    assert all("1 açılış, 1 risk bilinmiyor" in s and "0 kesin" in s for s in lines[:2])
    lines = _forward_lines(db,((T+D).isoformat(),(T+2*D).isoformat()))
    assert all("0 açılış" in s and "1 kesin, -1.00R" in s for s in lines[:2])


def test_flags_disable_entry_and_unhealthy_data_does_not_plan(db, monkeypatch):
    monkeypatch.setenv("PAPER_V52_ENABLED","false")
    monkeypatch.setenv("PAPER_V53_ENABLED","false")
    f.evaluate(db,"id",None,None,T,0,{},None)
    monkeypatch.setenv("PAPER_V53_ENABLED","true")
    monkeypatch.setattr(f,"_validated",lambda *_:(None,"STRATEGY_STALE_5m"))
    f.evaluate(db,"id",SimpleNamespace(symbol="EUR/USD"),None,T,0,{},None)
    assert db.execute("SELECT COUNT(*) FROM v5_forward").fetchone()[0] == 0
