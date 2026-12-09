from datetime import datetime, timedelta, UTC
import json
import sqlite3

from market_analyst import phase1_measurement as measurement
from market_analyst.phase1_backfill import replay

NOW=datetime(2026,12,9,10,tzinfo=UTC)


def test_observer_records_reference_gap_buy_and_sell(tmp_path,monkeypatch):
    monkeypatch.setenv("PAPER_PHASE1_MEASUREMENT_ENABLED","true")
    quote=dict(available=True,delay_status="REALTIME",bid=99.9,ask=100.2,spread=.3)
    audit=dict(reference_close=100,cost_evidence=quote)
    with sqlite3.connect(tmp_path/"paper.db") as db:
        measurement.initialize(db)
        measurement.initialize(db)
        measurement.entry(db,1,NOW,100.2,99.2,"BUY",0,audit)
        measurement.entry(db,2,NOW,99.9,100.9,"SELL",0,audit)
        rows=[json.loads(row[0]) for row in db.execute("SELECT payload FROM m1_entry ORDER BY trade_id")]
        assert abs(rows[0]["reference_gap_r"]-.2)<1e-10
        assert abs(rows[1]["reference_gap_r"]-.1)<1e-10


def test_repeated_evaluation_tracks_one_candidate_but_two_observations(tmp_path,monkeypatch):
    monkeypatch.setenv("PAPER_PHASE1_MEASUREMENT_ENABLED","true")
    path=tmp_path/"paper.db"
    with sqlite3.connect(path) as db:
        measurement.initialize(db)
    proposal=dict(side="WAIT",evidence=dict(reference_candle_at=NOW.isoformat(),
        attempts=[dict(model="trend_pullback",side="BUY",checks={"candle_body":False})]))
    review=dict(symbol="EUR/USD",decision="WAIT",blockers=["INSTRUMENT_SETUPS_NOT_CONFIRMED"])
    for seconds in (0,0,5):
        measurement.record_evaluation(path,proposal,review,NOW+timedelta(seconds=seconds),"main")
    with sqlite3.connect(path) as db:
        result=measurement.report(db,NOW)
        assert result["candidates"]==1 and result["evaluations"]==2
        assert result["single_failed"]=={"candle_body":1}


def test_touch_timestamps_and_incomplete_early_window():
    t=lambda n:(NOW+timedelta(minutes=n)).isoformat()
    result=measurement.path_summary([(t(5),t(10),.6,.2,"OBSERVED"),
                                    (t(10),t(15),2.1,.4,"OBSERVED")],NOW)
    assert result["first_observed_reach"]["0.25"]==[t(5),t(10)]
    assert result["first_observed_reach"]["2.0"]==[t(10),t(15)]
    assert result["mfe"]["r"]==2.1 and result["mae"]["r"]==.4
    assert result["first_15m"]["stop"]=="UNKNOWN"


def test_backfill_resolves_order_only_with_complete_price_side_and_sequence():
    trade=dict(opened_at=NOW.isoformat(),closed_at=(NOW+timedelta(minutes=5)).isoformat(),
        status="AMBIGUOUS",net_r=None,side="BUY",symbol="EUR/USD",entry=100,original_stop=99,
        tp1=101,tp2=None,friction=0)
    bars=[dict(at=NOW.isoformat(),open=100,high=100.4,low=99.8,close=100),
          dict(at=(NOW+timedelta(minutes=1)).isoformat(),open=100,high=101.2,low=99.8,close=100)]
    archive=dict(symbol="EUR/USD",side="BUY",price_side="BID",bars=bars)
    assert replay(trade,archive)["resolution"]=="TP1"
    assert replay(trade,{**archive,"bars":bars[1:]})["resolution"]=="AMBIGUOUS"
    assert replay(trade,{**archive,"price_side":"ASK"})["coverage"]=="SOURCE_MISMATCH"
    assert replay(trade,{**archive,"bars":[bars[0],{**bars[1],"low":98.9}]})["resolution"]=="AMBIGUOUS"


def test_measurement_does_not_change_entry_stop_targets_or_paper_result(tmp_path,monkeypatch):
    from test_observed_costs_and_matched_exits import NOW as OPENED, Candle, candidate, open_trade
    rows=[]
    for flag in ("false","true"):
        monkeypatch.setenv("PAPER_PHASE1_MEASUREMENT_ENABLED",flag)
        path=tmp_path/(flag+".db")
        journal=open_trade(path,candidate())
        bar=Candle(OPENED+timedelta(minutes=5),100,100.1,98.7,99.1)
        journal.observe("EUR/USD",[bar],OPENED+timedelta(minutes=10))
        with sqlite3.connect(path) as db:
            rows.append(db.execute("SELECT entry,original_stop,stop,tp1,tp2,status,net_r FROM v3_paper_trades").fetchall())
            if flag=="true":
                assert db.execute("SELECT outcome FROM m1_path_event").fetchone()==("SL",)
    assert rows[0]==rows[1]


def test_ig_history_fetch_is_bounded_and_only_uses_executable_side():
    from collections import Counter
    from types import SimpleNamespace
    from unittest.mock import Mock
    from market_analyst.phase1_backfill import ig_archive
    with sqlite3.connect(':memory:') as db:
        db.execute("""CREATE TABLE v3_paper_trades(id,status,net_r,mfe_r,mae_r,excursion_bars,
            opened_at,closed_at,symbol,side,entry)""")
        for trade_id in (1,2,3):
            db.execute("INSERT INTO v3_paper_trades VALUES(?,'AMBIGUOUS',NULL,NULL,NULL,0,?,?,'EUR/USD','BUY',100)",
                       (trade_id,NOW.isoformat(),(NOW+timedelta(minutes=5)).isoformat()))
        prices=dict(snapshotTimeUTC=NOW.isoformat(),**{k+"Price":{"bid":100,"ask":100.2}
                    for k in ("open","high","low","close")})
        provider=SimpleNamespace(environment="DEMO",configured=True,_history_offset_minutes=0,
            _historical_network_permitted=Mock(return_value=True),
            _bootstrap_network_permitted=Mock(return_value=True),
            discover_market=Mock(return_value=SimpleNamespace(ig_epic="demo")),
            _metrics=Counter(),_request=Mock(return_value={"prices":[prices]}))
        evidence=ig_archive(db,provider,limit=35)
        assert evidence["requests"]==provider._request.call_count==2
        assert all("resolution=MINUTE" in args.args[1] for args in provider._request.call_args_list)
        assert evidence["trades"]["1"]["bars"][0]["open"]==100
        picked=ig_archive(db,provider,limit=35,trade_id=3)
        assert set(picked["trades"])=={"3"}
