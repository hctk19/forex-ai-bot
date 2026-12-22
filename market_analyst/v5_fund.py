"""V5.4–7 research only. No routing, mutation of control trades or automatic promotion."""
from collections import Counter
from datetime import datetime, timedelta
import json
import logging
import os
from statistics import correlation, StatisticsError
from zoneinfo import ZoneInfo

from . import v51_stats, v55_paths as paths
from .v5_forward import SETUP
from .instrument_profiles import INSTRUMENT_PROFILES

LOG = logging.getLogger(__name__)
TZ = ZoneInfo("Europe/Istanbul")
dt = datetime.fromisoformat


def enabled():
    return os.getenv("PAPER_V5_FUND_ENABLED","true").lower() in {"1","true"}


def initialize(db):
    if not enabled():
        return
    db.execute("""CREATE TABLE IF NOT EXISTS v5_fund_v1(
        tid INTEGER PRIMARY KEY, decision TEXT NOT NULL, state TEXT NOT NULL, done INTEGER DEFAULT 0)""")
    return db.execute("SELECT COALESCE(MAX(id),0) FROM v5_forward").fetchone()[0]


def returns(feed, at):
    bars = [b for b in feed if b.timestamp+paths.STEP<=at][-25:]
    if not bars or at-bars[-1].timestamp>2*paths.STEP:
        return {}
    return {b.timestamp:b.close/a.close-1 for a,b in zip(bars,bars[1:])
            if a.close>0 and b.timestamp-a.timestamp==paths.STEP}


def overlap(symbol, side, other, direction, feeds, at):
    if symbol==other:
        return "SYMBOL"
    for group in ({"BRENT","WTI"},{"NAS100","SPX500","US30"}):
        if {symbol,other}<=group and side==direction:
            return "FACTOR"
    x,y = (returns(feeds.get(s,(None,[]))[1],at) for s in (symbol,other))
    keys = sorted(x.keys() & y.keys())
    if len(keys)<20:
        return "NO_CORRELATION_DATA"
    try:
        rho = correlation([x[k] for k in keys],[y[k] for k in keys])
    except StatisticsError:
        return "CONSTANT_SERIES"
    if rho*(1 if side==direction else -1)>=.8:
        return "CORRELATED"


def session(at):
    return at.astimezone(TZ).hour//6


def decision(history, symbol, side, regime, at, feeds, eligible):
    # Each admitted trade reserves one full risk unit. Never treat unknown USD as qualified.
    prior, limits = [], {}
    day = at.astimezone(TZ).date()
    monday = day-timedelta(days=day.weekday())
    closed = sorted((r for r in history if r["end"] and r["end"]<at and r["r"] is not None),
                    key=lambda r:r["end"])
    for r in closed:
        if (r["symbol"],r["side"],r["regime"],session(r["start"]))==(symbol,side,regime,session(at)):
            prior.append((r["id"],r["start"],r["end"],r["r"]))
    stats = v51_stats.summarize(prior)
    windows = [stats[k] for k in ("first","forward","independent")]
    warning = all(not w["insufficient_sample"] and w["mean_r"]<0 for w in windows[:2])
    for book in ("model","qualified"):
        if book=="qualified" and not eligible:
            limits[book]="INELIGIBLE"
            continue
        live = [r for r in history if r[book]=="KEEP" and (not r["end"] or r["end"]>=at)]
        total = peak = daily = weekly = 0.
        for r in closed:
            if r[book]!="KEEP":
                continue
            total+=r["r"]
            peak=max(peak,total)
            date=r["end"].astimezone(TZ).date()
            if date>=monday:
                weekly+=r["r"]
            if date==day:
                daily+=r["r"]
        reserve=len(live)+1
        if any(r[book]=="KEEP" and r["end"] and r["end"]<at and r["r"] is None
               and r["end"].astimezone(TZ).date()==day for r in history):
            reason="AMBIGUOUS_TODAY"
        elif reserve>3:
            reason="OPEN_CAP"
        elif daily-reserve < -3:
            reason="DAY_CAP"
        elif weekly-reserve < -8:
            reason="WEEK_CAP"
        elif total-peak-reserve < -16:
            reason="DRAWDOWN"
        else:
            reason=None
            for r in live:
                reason=overlap(symbol,side,r["symbol"],r["side"],feeds,at)
                if reason:
                    break
        limits[book]=reason or "KEEP"
    return dict(**limits, prior_n=len(prior), windows=[(w["n"],w["mean_r"]) for w in windows],
                warning=warning, session=session(at), insufficient_sample=stats["insufficient_sample"])


def records(db):
    for tid,symbol,regime,start,end,value,payload,decision_json,state,status in db.execute("""
        SELECT id,symbol,regime,opened,closed,net_r,payload,decision,state,status
        FROM v5_fund_v1 JOIN v5_forward ON tid=id ORDER BY id"""):
        trade=json.loads(payload)
        yield dict(id=tid,symbol=symbol,side=trade["side"],regime=regime,start=dt(start),
                   end=dt(end) if end else None,r=value if status=="CLOSED" else None,
                   path=json.loads(state),status=status,risk=trade["risk"]["status"],**json.loads(decision_json))


def finish(db, feeds, now, watermark):
    if watermark is None or not enabled():
        return
    for tid,symbol,source,opened,payload,state in db.execute("""SELECT tid,symbol,source,opened,payload,state
            FROM v5_fund_v1 JOIN v5_forward ON tid=id WHERE done=0""").fetchall():
        if symbol in feeds:
            path=json.loads(state)
            paths.advance(path,json.loads(payload),dt(opened),source,*feeds[symbol],now)
            db.execute("UPDATE v5_fund_v1 SET state=?,done=? WHERE tid=?",
                       (json.dumps(path,allow_nan=False),int(path.get("done",False)),tid))
    batch=[]
    for tid,symbol,label,opened,payload in db.execute("""SELECT id,symbol,regime,opened,payload FROM v5_forward
            WHERE lane=? AND id>? AND status='TRACKING' AND id NOT IN (SELECT tid FROM v5_fund_v1)""",
            (SETUP,watermark)):
        trade=json.loads(payload)
        path=paths.initial(dt(opened),trade,trade["atr"])
        batch.append((trade["spread"]/path["risk"],-path["target"],tid,symbol,label,dt(opened),trade,path))
    history=list(records(db)) if batch else []
    if batch:
        # Rank simultaneously at scan completion, using only data available before the earliest fill.
        cutoff=min(row[5] for row in batch)
        for cost,_,tid,symbol,label,start,trade,path in sorted(batch):
            result=decision(history,symbol,trade["side"],label,cutoff,feeds,trade["eligible"])
            result.update(rank_spread_r=cost,session=session(start),evaluated_at=now.isoformat())
            db.execute("INSERT INTO v5_fund_v1(tid,decision,state) VALUES(?,?,?)",
                       (tid,json.dumps(result,allow_nan=False),json.dumps(path,allow_nan=False)))
            LOG.info("PAPER_V5_BOOK | %s",json.dumps(dict(id=tid,symbol=symbol,**result)))
            history.append(dict(id=tid,start=start,end=None,symbol=symbol,side=trade["side"],**result))
    start=now.astimezone(TZ).replace(hour=0,minute=0,second=0,microsecond=0)
    LOG.info("PAPER_V5_FUND | %s",json.dumps(dict(new=len(batch),feeds=len(feeds),
             absent=sorted(set(INSTRUMENT_PROFILES)-feeds.keys()),total=db.execute("SELECT COUNT(*) FROM v5_fund_v1").fetchone()[0],
             today=summary(db,start,now+timedelta(microseconds=1))),allow_nan=False))


def metrics(rows):
    data=v51_stats.summarize([(r["id"],r["start"],r["end"],r["r"]) for r in rows])
    return {k:data[k] for k in ("n","wins","mean_r","total_r","profit_factor","max_drawdown_r","win_rate_pct","insufficient_sample")}


def summary(db,start,end):
    rows=list(records(db))
    opened=[r for r in rows if start<=r["start"]<end]
    ends=[r for r in rows if r["end"] and start<=r["end"]<end]
    closed=[r for r in ends if r["r"] is not None]
    report=dict(opened=len(opened),ambiguous=len(ends)-len(closed),control=metrics(closed),
                risk=Counter(r["risk"] for r in opened),paired={},losses=Counter(),post=Counter(),
                warned=metrics([r for r in closed if r["warning"]]))
    for book in ("model","qualified"):
        report[book]=metrics([r for r in closed if r[book]=="KEEP"])
        report[book]["decisions"]=Counter(r[book] for r in opened)
        report[book]["skipped"]=metrics([r for r in closed if r[book]!="KEEP"])
        cohort=v51_stats.summarize([(r["id"],r["start"],r["end"],r["r"]) for r in rows
                    if r[book]=="KEEP" and r["r"] is not None and r["end"]<end])
        report[book]["validation"]=[cohort[k]["n"] for k in ("first","forward","independent")]
    for name in paths.POLICIES:
        deltas=[]
        for r in rows:
            arm=r["path"]["arms"][name]
            if r["r"] is None or arm.get("net_r") is None:
                continue
            if start<=max(r["end"],dt(arm["at"]))<end:
                deltas.append(arm["net_r"]-r["r"])
        report["paired"][name]=dict(n=len(deltas),delta_r=sum(deltas) if deltas else None)
    for r in closed:
        if r["r"]<0:
            report["losses"][paths.segment(r["path"])]+=1
    for r in rows:
        post=r["path"]["post"]
        if post and post.get("done") and r["r"] is not None and r["r"]<0 and start<=dt(post["at"])<end:
            report["post"][post["outcome"]]+=1
    return report
