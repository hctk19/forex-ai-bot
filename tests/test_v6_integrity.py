import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from market_analyst import v6_audit, v51_reference
from market_analyst.ig_streaming import IGStreamingManager
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.models import Timeframe

NOW=datetime(2026,12,30,10,0,tzinfo=UTC)


def test_read_only_audit_has_no_false_broker_verification():
    db=sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE v3_paper_trades(id,symbol,side,opened_at,closed_at,entry,original_stop,
        tp1,tp2,partial,friction,net_r,status)""")
    rows=[(i,"A","BUY",NOW.isoformat(),(NOW+timedelta(minutes=5)).isoformat(),100,98,104,None,0,.5,r,state)
          for i,r,state in [(1,1.4,"CLOSED"),(2,1.4,"CLOSED"),(3,99,"CLOSED"),(4,None,"AMBIGUOUS")]]
    db.executemany("INSERT INTO v3_paper_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",rows)
    v6_audit.initialize(db)
    bar=SimpleNamespace(timestamp=NOW,open=100,high=104,low=100,close=104)
    for i in (2,3):
        v6_audit.record_fill(db,i,bar,"IG",bar,reason="TP1",fill=104,partial_before=False,status="CLOSED")
    db.execute("PRAGMA query_only=ON")
    report=v6_audit.audit_main(db)
    assert [r["classification"] for r in report]==["HISTORICAL_MODEL_ONLY","MODEL_RECONCILED","INCONSISTENT","UNRESOLVED"]
    assert all(not r["broker_verified"] for r in report)


def test_shadow_concentration_not_profitability_certification():
    db=sqlite3.connect(":memory:")
    db.execute("CREATE TABLE v5_forward(lane,symbol,status,net_r,payload)")
    p=json.dumps({"risk":{"status":"UNKNOWN"},"eligible":False})
    db.executemany("INSERT INTO v5_forward VALUES(?,?,?,?,?)",[
        ("A","WTI","CLOSED",30,p),("A","BRENT","CLOSED",20,p),("A","EUR/USD","CLOSED",-10,p),
        ("A","XAU/USD","AMBIGUOUS",None,p)])
    db.execute("PRAGMA query_only=ON")
    lane=v6_audit.audit_shadow(db)["A"]
    assert lane["total_r"]==40 and lane["excluding_energy_pair_r"]==-10
    assert lane["qualified_closed"]==0 and lane["states"]["AMBIGUOUS"]==1


def quote(at,bid=1.2,ask=1.21,delay="REALTIME"):
    return dict(available=True,delay_status=delay,quote_at=at.isoformat(),bid=bid,ask=ask)


def test_conversion_as_of_preserves_previous_quote_and_no_future():
    db=sqlite3.connect(":memory:")
    v51_reference.remember(db,"GBP/USD",quote(NOW))
    v51_reference.remember(db,"GBP/USD",quote(NOW+timedelta(seconds=10),1.3,1.31))
    v51_reference.remember(db,"GBP/USD",quote(NOW+timedelta(seconds=3),1.4,1.41,delay="DELAYED"))
    assert v51_reference.rate(db,"GBP",(NOW+timedelta(seconds=5)).isoformat())[:2]==(1.21,1.2)
    assert v51_reference.rate(db,"GBP",(NOW+timedelta(seconds=11)).isoformat())[:2]==(1.31,1.3)
    assert v51_reference.rate(db,"GBP",(NOW+timedelta(seconds=41)).isoformat()) is None
    assert v51_reference.rate(db,"GBP",(NOW-timedelta(seconds=1)).isoformat()) is None


def test_contract_coverage_is_not_broker_verification(monkeypatch):
    monkeypatch.setenv("V3_PAPER_USD_TICK_SPECS","{}")
    monkeypatch.setenv("PAPER_V51_MT5_CONTRACTS",'{"EUR/USD":{"source":"WRONG"}}')
    result=v51_reference.coverage()
    assert "EUR/USD" in result["invalid"] and not result["broker_verified"]
    assert result["total"]==len(result["missing"])+len(result["invalid"])+len(result["configured_shape_only"])


def test_delayed_ticks_cannot_create_canonical_fallback_and_old_tick_cannot_replace_quote(tmp_path):
    store=CommodityCandleStore(database_url="",sqlite_path=tmp_path/"candles.sqlite3")
    manager=IGStreamingManager(SimpleNamespace(configured=False),store)
    manager._epic_to_symbol={"E":"XAU/USD"}
    def update(at,delay,bid="2499"):
        manager.handle_price_update("E",{"TIMESTAMP":str(int(at.timestamp()*1000)),
            "BIDPRICE1":bid,"ASKPRICE1":"2501","DLG_FLAG":"DEAL","DELAY":delay},received_at=at+timedelta(seconds=2))
    update(NOW,"1")
    update(NOW+timedelta(minutes=5),"1")
    assert not store.completed_candles("XAU/USD",Timeframe.M5,10)
    update(NOW+timedelta(minutes=6),"0")
    update(NOW+timedelta(minutes=5,seconds=30),"0","2490")
    assert manager.paper_quote("XAU/USD")["bid"]==2499
    update(NOW+timedelta(minutes=10),"0")
    assert len(store.completed_candles("XAU/USD",Timeframe.M5,10))==1
