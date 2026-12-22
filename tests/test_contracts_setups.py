from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import sqlite3

import pytest
from market_analyst import v51_reference as ref, v53_setup as strategy, phase3_entry
from market_analyst.instrument_profiles import get_profile, INSTRUMENT_PROFILES
from market_analyst.models import Candle, Timeframe

NOW = datetime(2026,12,22,15,10,tzinfo=UTC)


def make(i, minutes=5, o=100, h=101, l=99, c=100):
    return Candle(timestamp=NOW-timedelta(minutes=i*minutes),open=o,high=h,low=l,close=c)


def history():
    return {tf:[make(i,m) for i in reversed(range(1,65))]
            for tf,m in ((Timeframe.M5,5),(Timeframe.M15,15),(Timeframe.H1,60))}


def test_complete_registry():
    assert len(INSTRUMENT_PROFILES)==48
    assert len({strategy.rule(p) for p in INSTRUMENT_PROFILES.values()})==7


@pytest.mark.parametrize("symbol", ["EUR/USD","USD/JPY","XAU/USD","XAG/USD","NATGAS",
                                    "WTI","BRENT","NAS100"])
def test_frozen_trigger_both_directions(symbol,monkeypatch):
    p = get_profile(symbol)
    monkeypatch.setattr(phase3_entry,"opposing_targets",lambda h,s,price:[price+10*s])
    for side in (1,-1):
        data = history()
        monkeypatch.setattr(strategy,"trend",lambda _:side)
        bars = data[Timeframe.M5]
        if symbol == "XAU/USD":
            bars[-1]=make(1,h=100.8,l=98.5,c=100.5)
        elif symbol in ("WTI","BRENT"):
            bars[-2]=make(2,h=102,c=101.5)
            bars[-1]=make(1,o=101.5,h=102,l=100.8,c=101.7)
        else:
            bars[-1]=make(1,h=103,l=99.5,c=102)
        if side==-1:
            bars[-2:] = [Candle(timestamp=b.timestamp,open=200-b.open,low=200-b.high,
                                high=200-b.low,close=200-b.close) for b in bars[-2:]]
        result = strategy.plan(p,data,NOW)
        assert result["state"]=="TRIGGERED"
        assert result["side"]==("BUY" if side==1 else "SELL")
        assert side*(result["reference"]-result["stop"])>0
        assert result["ready_at"]==NOW
        assert result["evidence"]["stop_invalidation"]


def test_no_target_and_inactive_session(monkeypatch):
    data=history()
    data[Timeframe.M5][-1]=make(1,h=103,c=102)
    monkeypatch.setattr(phase3_entry,"opposing_targets",lambda *args:[])
    assert strategy.plan(get_profile("XAG/USD"),data,NOW)["reason"]=="NO_STRUCTURAL_REWARD"
    assert strategy.plan(get_profile("NAS100"),data,NOW-timedelta(hours=5))["state"]=="NO_TRIGGER"


def estimate(db,symbol,entry,stop,tp):
    t=SimpleNamespace(symbol=symbol,side="BUY",entry=entry,stop=stop,target=tp,estimated_slippage=0)
    r=ref.supplement(db,t,{"status":"UNKNOWN","reason":"MISSING_USD_TICK_SPEC"},NOW.isoformat())
    assert r["status"]=="UNKNOWN"
    return r["scenario"]


def test_fx_rates_and_public_data_never_pass():
    db=sqlite3.connect(":memory:")
    assert estimate(db,"NAS100",20000,19880,20240)["stop_usd"]==120
    assert estimate(db,"USD/JPY",161,160,163)["stop_usd"]==6.25
    assert estimate(db,"XAG/USD",30,29.9,30.2)["stop_usd"]==pytest.approx(5)
    for age in (31, -1, 2):
        db.execute("DROP TABLE IF EXISTS v51_fx")
        ref.remember(db,"USD/JPY",dict(available=True,delay_status="REALTIME",bid=160,ask=161,
                     quote_at=(NOW-timedelta(seconds=age)).isoformat()))
        x=estimate(db,"EUR/JPY",180,179,182)
        if age==2:
            assert x["stop_usd"]==6.25 and x["target_usd"]==pytest.approx(2000/161)
        else:
            assert "stop_usd" not in x
    db.close()


def test_private_export_uses_fresh_conversion_and_price_guard(monkeypatch):
    from tools.import_paper_spec import convert
    import json
    row=dict(connected="1",accountCcy="USD",profitCcy="JPY",symbol="USDJPY",
             tick=".001",loss=".62",profit=".62",minimum=".01",step=".01",
             size="100000",bid=161,ask=161.01,mode="0")
    specs, errors=convert([row],["USD/JPY"])
    assert specs and not errors
    monkeypatch.setenv("PAPER_V51_MT5_CONTRACTS",json.dumps(specs))
    t=SimpleNamespace(symbol="USD/JPY",side="BUY",entry=161,stop=160,target=163,
                      estimated_slippage=0,equity=1000)
    result=ref.configured(None,t,NOW.isoformat())
    assert result["status"]=="REJECT" and result["stop_usd"]==pytest.approx(6.25)
    t.entry=16100
    assert ref.configured(None,t,NOW.isoformat()) is None
    for bad in (dict(connected="0"),dict(accountCcy="EUR"),dict(step=0)):
        assert not convert([dict(row,**bad)],["USD/JPY"])[0]


def test_report_labels_scenarios_separately():
    from market_analyst.paper_report_telegram import _risk_label
    assert "bilinmiyor" in _risk_label("{}")
    scenario = '{"risk":{"scenario":{"stop_usd":4,"target_usd":10}}}'
    assert "onaysız" in _risk_label(scenario)
    assert "−$4.00" in _risk_label(scenario)
    assert "demo modeli" in _risk_label('{"risk":{"stop_usd":2,"target_usd":6}}')
