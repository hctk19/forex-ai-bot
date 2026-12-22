from datetime import UTC, datetime, timedelta
import json
import sqlite3
import pytest
from market_analyst import v5_forward as f, v5_fund as fund, v55_paths as p
from market_analyst.models import Candle
from market_analyst.paper_report_telegram import fund_lines
from market_analyst.phase5_daily import fund_periods
from market_analyst.phase3_entry import VERSION

T=datetime(2026,12,23,9,tzinfo=UTC)
D=p.STEP
trade=dict(entry=100.,original_stop=99.,side="BUY",tp1=102.,friction=0.,spread=0.,
           atr=1.,risk={"status":"UNKNOWN"},eligible=False)


def bar(i,h=100.2,l=99.8,c=100.):
    return Candle(timestamp=T+i*D,open=100.,high=h,low=l,close=c)


def test_arm_order_and_return():
    path=p.initial(T,trade,1)
    bars=[bar(0,101.6,c=101.55),Candle(timestamp=T+D,open=101.55,high=101.6,low=98.9,close=100.)]
    p.advance(path,trade,T,"a","a",bars,T+2*D)
    arms=path["arms"]
    assert [arms[k]["net_r"] for k in ("half","breakeven","lock","extend")]==[0,0,.5,-1]
    assert p.segment(path)=="GAVE_BACK_1R"
    p.advance(path,trade,T,"a","a",bars+[bar(i) for i in range(2,8)],T+8*D)
    assert path["post"]["outcome"]=="RECLAIMED_ENTRY" and path["done"]


def test_half_and_extension():
    path=p.initial(T,trade,1)
    p.advance(path,trade,T,"a","a",[bar(0,101.2,c=101.1),bar(1,102.1)],T+2*D)
    assert path["arms"]["half"]["net_r"]==1.5
    assert "at" not in path["arms"]["extend"]
    p.advance(path,trade,T,"a","a",[bar(2,103)],T+3*D)
    assert path["arms"]["extend"]["net_r"]==2.5


def test_sell_and_stall():
    sell=dict(trade,side="SELL",original_stop=101.,tp1=98.)
    path=p.initial(T,sell,1)
    p.advance(path,sell,T,"a","a",[bar(i) for i in range(6)]+[bar(6,l=97)],T+7*D)
    assert path["arms"]["stall"]["net_r"]==0
    assert path["arms"]["half"]["net_r"]==1.5


@pytest.mark.parametrize("i,delay,source",[(0,0,"a"),(0,1,"a"),(1,0,"a"),(0,0,"b")])
def test_exclusions(i,delay,source):
    start=T+timedelta(seconds=delay)
    path=p.initial(start,trade,1)
    p.advance(path,trade,start,"a",source,[bar(i,103,98)],T+2*D)
    assert all(a["net_r"] is None for a in path["arms"].values())


def test_correlation():
    data=[bar(i,c=100.+(i%3)*.04) for i in range(-25,0)]
    feeds={s:("x",data) for s in ("A","B")}
    assert fund.overlap("A","BUY","B","BUY",feeds,T)=="CORRELATED"
    assert fund.overlap("A","BUY","B","SELL",feeds,T) is None
    assert fund.overlap("A","BUY","B","SELL",{},T)=="NO_CORRELATION_DATA"


def test_learning_and_loss_caps():
    rows=[dict(id=i,start=T-(90-2*i)*timedelta(seconds=1),end=T-(89-2*i)*timedelta(seconds=1),
               symbol="A",side="BUY",regime="X",r=-1,model="KEEP",qualified="KEEP") for i in range(40)]
    # All samples must be in the same Istanbul session.
    at=T+timedelta(hours=1)
    for row in rows:
        row["start"]+=timedelta(minutes=30)
        row["end"]+=timedelta(minutes=30)
    rows.append(dict(rows[0],id=50,end=at+D,r=100))
    d=fund.decision(rows,"A","BUY","X",at,{},True)
    assert d["prior_n"]==40 and d["warning"] and d["insufficient_sample"]
    assert d["qualified"]=="DAY_CAP"


def test_db_and_periods(tmp_path,monkeypatch):
    monkeypatch.setenv("PAPER_V5_FUND_ENABLED","true")
    db=sqlite3.connect(tmp_path/(VERSION+".sqlite3"))
    f.initialize(db)
    mark=fund.initialize(db)
    db.execute("""INSERT INTO v5_forward(lane,symbol,regime,opened,source,payload,next_bar,status)
                VALUES(?,?,?,?,?,?,?,'TRACKING')""",(f.SETUP,"A","UP",T.isoformat(),"a",json.dumps(trade),T.isoformat()))
    fund.finish(db,{},T,mark)
    fund.finish(db,{},T,mark)
    record,=fund.records(db)
    assert record["model"]=="KEEP" and record["qualified"]=="INELIGIBLE"
    bars=[bar(0,103)]
    f.observe(db,"A","a",bars,T+D)
    fund.finish(db,{"A":("a",bars)},T+D,mark)
    report=fund.summary(db,T,T+2*D)
    assert report["paired"]["half"]==dict(n=1,delta_r=-.5)
    assert report["qualified"]["n"]==0 and report["model"]["n"]==1
    db.commit()
    db.close()
    periods=fund_periods(tmp_path/"main.sqlite3",T.date()+timedelta(days=2))
    assert periods["fund_week"]["control"]["n"]==1 and periods["fund"]["control"]["n"]==0
    assert "Hafta" in " ".join(fund_lines(periods))
    monkeypatch.setenv("PAPER_V5_FUND_ENABLED","false")
    assert not fund_periods(tmp_path/"main.sqlite3",T.date())


@pytest.mark.parametrize("days,n,expected",[(0,3,"DAY_CAP"),(1,8,"WEEK_CAP"),(8,16,"DRAWDOWN")])
def test_reservations(days,n,expected):
    end=T-timedelta(days=days,minutes=1)
    rows=[dict(id=i,start=end-D,end=end,symbol="A",side="BUY",regime="X",r=-1,
               model="KEEP",qualified="INELIGIBLE") for i in range(n)]
    verdict=fund.decision(rows,"A","BUY","X",T,{},True)
    assert verdict["model"]==expected and verdict["qualified"]=="KEEP"


def test_factor_and_stop_gap():
    assert fund.overlap("NAS100","BUY","SPX500","BUY",{},T)=="FACTOR"
    path=p.initial(T,trade,1.)
    p.advance(path,trade,T,"a","a",[Candle(timestamp=T,open=98.,low=97.,high=99.,close=98.)],T+D)
    assert path["arms"]["lock"]["net_r"]==-2


def test_scan_integration(tmp_path,monkeypatch,caplog):
    from market_analyst.phase3_lab import Phase3Lab
    monkeypatch.setenv("PAPER_PHASE3_PATH_AUDIT_ENABLED","true")
    monkeypatch.setenv("PAPER_V5_FUND_ENABLED","true")
    lab=Phase3Lab(tmp_path/"main.sqlite3")
    assert lab.watermark==0
    with caplog.at_level("INFO", logger=fund.__name__):
        lab.report(T)
    assert "PAPER_V5_FUND |" in caplog.text
