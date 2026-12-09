"""Append a conservative M1 backfill without rewriting original paper trades.

Input {"source":"broker archive identifier","trades":{"55":{"symbol":"USD/JPY",
"side":"BUY","price_side":"BID","bars":[{"at":"UTC ISO timestamp","open":1,
"high":1.1,"low":.9,"close":1}]}}}. Each bar must represent the specified
executable price side. No synthetic spread or OHLC ordering is imposed.
"""
from argparse import ArgumentParser
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from math import isfinite
from pathlib import Path
import sqlite3
from urllib.parse import quote, urlencode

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


def candidates(db, limit, trade_id=None):
    db.row_factory=sqlite3.Row
    return db.execute("""SELECT * FROM v3_paper_trades
        WHERE (? IS NULL OR id=?) AND (status='AMBIGUOUS' OR (status='CLOSED' AND net_r<0 AND
            (COALESCE(excursion_bars,0)=0 OR mfe_r IS NULL OR mae_r IS NULL)))
        ORDER BY (status='AMBIGUOUS') DESC,id LIMIT ?""",(trade_id,trade_id,limit)).fetchall()


def ig_archive(db, provider, *, limit, max_requests=2, trade_id=None):
    """Fetch only bounded DEMO M1 windows using the provider's existing budgets."""
    from .ig_provider import IGUnavailable, _is_historical_allowance_error, _parse_timestamp
    from .models import Timeframe

    if not 1<=max_requests<=2 or not 1<=limit<=35:
        raise ValueError("M1 request bounds exceeded")
    if provider.environment!="DEMO" or not provider.configured:
        raise ValueError("Configured IG DEMO access is required")
    requests=0
    trades={}
    for row in candidates(db,limit,trade_id):
        if requests>=max_requests:
            break
        if not row["closed_at"]:
            continue
        start=datetime.fromisoformat(row["opened_at"]).astimezone(UTC)
        end=datetime.fromisoformat(row["closed_at"]).astimezone(UTC)
        points=int((end-start).total_seconds()//60)+2
        if points<2 or points>180:
            continue
        symbol=row["symbol"]
        if not (provider._historical_network_permitted(symbol,Timeframe.M5)
                and provider._bootstrap_network_permitted(points,gap_repair=True)):
            break
        market=provider.discover_market(symbol)
        if market is None:
            continue
        shift=timedelta(minutes=provider._history_offset_minutes or 0)
        params={"resolution":"MINUTE","pageSize":points,"pageNumber":1,
                "from":(start+shift).strftime("%Y-%m-%dT%H:%M:%S"),
                "to":(end+shift).strftime("%Y-%m-%dT%H:%M:%S")}
        requests+=1
        provider._metrics["historical_requests"]+=1
        provider._metrics["historical_points_requested"]+=points
        try:
            payload=provider._request("GET","/prices/"+quote(market.ig_epic,safe="")+"?"+urlencode(params),version="3")
        except IGUnavailable as exc:
            if _is_historical_allowance_error(exc.error_code):
                provider._open_historical_circuit()
            break
        side="bid" if row["side"]=="BUY" else "ask"
        bars=[]
        for item in payload.get("prices",()) or ():
            try:
                stamp=_parse_timestamp(item.get("snapshotTimeUTC"))
                if not stamp or stamp < start or stamp+STEP>end:
                    continue
                prices={k:item[k+"Price"][side] for k in ("open","high","low","close")}
            except (KeyError,TypeError,AttributeError):
                continue
            # Missing broker price-side data are not replaced by mid or another side.
            if all(type(v) in (int,float) and isfinite(v) and v>0 for v in prices.values()):
                bars.append(dict(at=stamp.isoformat(),**prices))
        # Refuse any unverified historical-to-ledger price scale.
        if bars and abs(bars[0]["open"]/row["entry"]-1)>.02:
            continue
        trades[str(row["id"])]=dict(symbol=symbol,side=row["side"],price_side=side.upper(),bars=bars)
    return dict(source="IG DEMO /prices V3 MINUTE",requests=requests,trades=trades)


def reconcile(db, archive, limit=35, *, trade_id=None):
    if not 1<=limit<=35:
        raise ValueError("limit must be 1..35")
    source=archive.get("source")
    if not isinstance(source,str) or not source.strip():
        raise ValueError("archive provenance is required")
    db.row_factory=sqlite3.Row
    initialize(db)
    trades=candidates(db,limit,trade_id)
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
    parser.add_argument("archive",type=Path,nargs="?")
    parser.add_argument("--ig",action="store_true",help="Explicitly fetch up to two bounded IG DEMO windows")
    parser.add_argument("--limit",type=int,default=35)
    parser.add_argument("--trade-id",type=int)
    args=parser.parse_args()
    if args.ig == bool(args.archive):
        parser.error("specify exactly one of archive or --ig")
    with closing(sqlite3.connect(args.database.resolve().as_uri()+"?mode=rw",uri=True)) as db,db:
        if args.ig:
            from .ig_provider import IGMarketDataProvider
            archive=ig_archive(db,IGMarketDataProvider(environment="DEMO"),limit=args.limit,trade_id=args.trade_id)
        else:
            archive=json.loads(args.archive.read_text(encoding="utf-8"))
        result=reconcile(db,archive,args.limit,trade_id=args.trade_id)
    print(json.dumps(result,indent=2,ensure_ascii=False))


if __name__=="__main__":
    main()
