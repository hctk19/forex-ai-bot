"""Append a conservative M1 backfill without rewriting original paper trades.

Input {"source":"broker archive identifier","trades":{"55":{"symbol":"USD/JPY",
"side":"BUY","price_side":"BID","bars":[{"at":"UTC ISO timestamp","open":1,
"high":1.1,"low":.9,"close":1}]}}}. Each bar must represent the specified
executable price side. No synthetic spread or OHLC ordering is imposed.
"""
from argparse import ArgumentParser
from contextlib import closing
from datetime import datetime, timedelta
import json
from math import isfinite
from pathlib import Path
import sqlite3

from .phase1_measurement import _digest, initialize, path_summary

STEP=timedelta(minutes=1)


def replay(trade, archive):
    opened=datetime.fromisoformat(trade["opened_at"])
    closed=datetime.fromisoformat(trade["closed_at"]) if trade["closed_at"] else None
    result={"origin":"BACKFILL","original_status":trade["status"],
            "original_net_r":trade["net_r"],"resolution":"AMBIGUOUS","coverage":"MISSING"}
    if not archive or closed is None:
        return result
    buy=trade["side"]=="BUY"
    if (archive.get("symbol"),archive.get("side"),archive.get("price_side")) != (
            trade["symbol"],trade["side"],"BID" if buy else "ASK"):
        return {**result,"coverage":"SOURCE_MISMATCH"}
    risk=abs(trade["entry"]-trade["original_stop"])+(trade["friction"] or 0)
    if risk<=0:
        return {**result,"coverage":"RISK_UNAVAILABLE"}
    direction=1 if buy else -1
    expected=opened.replace(second=0,microsecond=0)
    if expected<opened:
        expected+=STEP
    exact_open=expected==opened
    received=[]
    for bar in archive.get("bars", ()):
        try:
            start=datetime.fromisoformat(bar["at"])
            if start.utcoffset() is None:
                return {**result,"coverage":"BAD_TIMESTAMP"}
            o,h,l,c=(bar[k] for k in ("open","high","low","close"))
            if not all(type(p) in (int,float) and 0<p and isfinite(p) for p in (o,h,l,c)):
                return {**result,"coverage":"BAD_OHLC"}
            if not l<=min(o,c)<=max(o,c)<=h:
                return {**result,"coverage":"BAD_OHLC"}
            if start<expected or start+STEP>closed:
                continue
            received.append((start,h,l))
        except (KeyError,TypeError,ValueError):
            return {**result,"coverage":"BAD_ARCHIVE"}
    records=[]
    exit_at=None
    evaluation_complete=True
    stop=trade["original_stop"]
    target=trade["tp1"]
    for start,high,low in received:
        if start!=expected:
            evaluation_complete=False
            break
        expected=start+STEP
        hit_stop=low<=stop if buy else high>=stop
        hit_target=high>=target if buy else low<=target
        state="OBSERVED"
        favorable=max(0,direction*((high if buy else low)-trade["entry"])/risk)
        adverse=max(0,-direction*((low if buy else high)-trade["entry"])/risk)
        if hit_stop or hit_target:
            # A tiered target changes the modeled stop after a partial exit.
            # Without exact transition evidence, stop this reconstruction here.
            state=("AMBIGUOUS" if hit_stop and hit_target or hit_target and trade["tp2"] is not None
                   else "SL" if hit_stop else "TP1")
            favorable=adverse=None
            exit_at=expected
        records.append((start.isoformat(),expected.isoformat(),favorable,adverse,state))
        if exit_at:
            break
    measurement=path_summary(records,opened,ended=exit_at)
    complete=exact_open and evaluation_complete and (exit_at is not None or expected==closed)
    resolution=records[-1][4] if complete and exit_at is not None else "AMBIGUOUS"
    return {**result,**measurement,"resolution":resolution,
            "coverage":"COMPLETE" if complete else "PARTIAL" if records else "MISSING",
            "source_resolution":"M1","resolved_at":exit_at.isoformat() if resolution in ("TP1","SL") else None,
            "measured_bars":len(records)}


def reconcile(db, archive, limit=35):
    if not 1<=limit<=35:
        raise ValueError("limit must be 1..35")
    source=archive.get("source")
    if not isinstance(source,str) or not source.strip():
        raise ValueError("archive provenance is required")
    db.row_factory=sqlite3.Row
    initialize(db)
    trades=db.execute("""SELECT * FROM v3_paper_trades
        WHERE status='AMBIGUOUS' OR (status='CLOSED' AND net_r<0 AND
            (COALESCE(excursion_bars,0)=0 OR mfe_r IS NULL OR mae_r IS NULL))
        ORDER BY id LIMIT ?""",(limit,)).fetchall()
    output=[]
    for row in trades:
        data=archive.get("trades",{}).get(str(row["id"]))
        result=replay(row,data)
        source_key=_digest(source,data)
        db.execute("INSERT OR IGNORE INTO m1_history_review VALUES(?,?,?)",
                   (row["id"],source_key,json.dumps({**result,"source":source},allow_nan=False)))
        output.append(dict(trade_id=row["id"],**result))
    return output


def main():
    parser=ArgumentParser(description=__doc__)
    parser.add_argument("database",type=Path)
    parser.add_argument("archive",type=Path)
    parser.add_argument("--limit",type=int,default=35)
    args=parser.parse_args()
    with closing(sqlite3.connect(args.database.resolve().as_uri()+"?mode=rw",uri=True)) as db,db:
        result=reconcile(db,json.loads(args.archive.read_text(encoding="utf-8")),args.limit)
    print(json.dumps(result,indent=2,ensure_ascii=False))


if __name__=="__main__":
    main()
