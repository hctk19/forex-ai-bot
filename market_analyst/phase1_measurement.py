"""Phase 1 observer. Writes only m1_* evidence; paper decisions remain authoritative."""
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import logging
from math import isfinite
import os
import sqlite3

LOG = logging.getLogger(__name__)
LEVELS = (.25, .5, 1., 2.)
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS m1_evaluations (
        id TEXT PRIMARY KEY, seen_at TEXT NOT NULL, symbol TEXT NOT NULL, policy TEXT NOT NULL,
        candidate_id TEXT, candle_at TEXT, setup TEXT, side TEXT, decision TEXT NOT NULL,
        opened INTEGER NOT NULL, blockers TEXT NOT NULL, checks TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS m1_evaluations_time ON m1_evaluations(seen_at)",
    """CREATE TABLE IF NOT EXISTS m1_entry (
        trade_id INTEGER PRIMARY KEY, opened_at TEXT NOT NULL, payload TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS m1_path_event (
        trade_id INTEGER NOT NULL, source TEXT NOT NULL, time_start TEXT NOT NULL, time_end TEXT NOT NULL,
        favorable_r REAL, adverse_r REAL, outcome TEXT NOT NULL,
        PRIMARY KEY(trade_id,source,time_start))""",
    """CREATE TABLE IF NOT EXISTS m1_history_review (
        trade_id INTEGER NOT NULL, source TEXT NOT NULL, payload TEXT NOT NULL,
        PRIMARY KEY(trade_id,source))""",
)


def enabled():
    return os.getenv("PAPER_PHASE1_MEASUREMENT_ENABLED", "false").lower() == "true"


def initialize(db):
    for statement in SCHEMA:
        db.execute(statement)


@contextmanager
def isolated(db):
    db.execute("SAVEPOINT phase1_observe")
    try:
        yield
    except Exception:
        db.execute("ROLLBACK TO phase1_observe")
        LOG.warning("PAPER_PHASE1_WRITE_FAILED", exc_info=True)
    finally:
        db.execute("RELEASE phase1_observe")


def _json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)


def _digest(*values):
    return sha256(_json(values).encode()).hexdigest()


def record_evaluation(path, proposal, review, now, policy):
    if not enabled():
        return
    from contextlib import closing
    with closing(sqlite3.connect(path, timeout=.2)) as db, db:
        evidence = proposal.get("evidence", {})
        bar = evidence.get("reference_candle_at")
        if bar:
            bar = datetime.fromisoformat(bar).astimezone(UTC).isoformat()
        attempts = list(evidence.get("attempts") or ())
        if not attempts:
            attempts = [dict(model=evidence.get("setup"), side=proposal.get("side"), checks={})]
        findings = review.get("findings") or ()
        blockers = review.get("blockers") or []
        for attempt in attempts:
            model, side = attempt.get("model"), attempt.get("side")
            selected = (model == proposal.get("reason") or model == evidence.get("closest_model")) and side == proposal.get("side")
            candidate_id = _digest(review["symbol"],bar,model,side) if bar and model and side in ("BUY","SELL") else None
            metric = {**evidence.get("check_measurements",{}), **attempt.get("check_measurements",{})}
            checks = {**evidence.get("base_checks",{}), **attempt.get("checks",{})}
            trace = {name:dict(status="NOT_EVALUATED" if passed is None else "PASS" if passed else "FAIL",
                               **metric.get(name,dict(value=passed,operator="==",threshold=True,unit="predicate")))
                     for name,passed in checks.items()}
            if selected and findings:
                trace["reviewers"]={f['agent']:dict(status="PASS" if f['passed'] else "FAIL",
                                    reason=f['reason'],metrics=f['metrics']) for f in findings}
            else:
                trace["reviewers"]={"status":"NOT_EVALUATED"}
            first = [k for k,val in checks.items() if val is False]
            reasons = blockers if selected or not candidate_id else first + (
                ["NOT_SELECTED"] if not first and proposal.get("accepted") else
                blockers if not first else [])
            decision = review["decision"] if selected or not candidate_id else "WAIT"
            opened = int(selected and review.get("paper_opened",False))
            key = _digest(now.isoformat(),policy,candidate_id,review["symbol"],model,side)
            db.execute("INSERT OR IGNORE INTO m1_evaluations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (key,now.isoformat(),review["symbol"],policy,candidate_id,bar,model,side,
                        decision,opened,_json(reasons),_json(trace)))


def entry(db, trade_id, opened, fill, stop, side, friction, audit):
    if not enabled():
        return
    with isolated(db):
        quote = audit.get("cost_evidence") or {}
        observed = quote.get("available") and quote.get("delay_status") == "REALTIME"
        direction = 1 if side == "BUY" else -1
        bid,ask = quote.get("bid"),quote.get("ask")
        executable = (ask if direction==1 else bid) if observed else None
        close = audit.get("reference_close")
        risk = abs(fill-stop)+friction
        payload = dict(signal_close=close,paper_fill=fill,risk_price=risk,bid=bid,ask=ask,
                       spread=quote.get("spread"),quote_at=quote.get("quote_at"),source=quote.get("provider"),
                       fill_model=quote.get("fill_model"),executable_px=executable,
                       reference_gap_r=direction*(executable-close)/risk
                       if executable is not None and close is not None and risk>0 else None)
        db.execute("INSERT OR IGNORE INTO m1_entry VALUES(?,?,?)",(trade_id,opened.isoformat(),_json(payload)))


def path_event(db, trade_id, start, end, favorable_r, adverse_r, outcome):
    if enabled():
        with isolated(db):
            db.execute("INSERT OR IGNORE INTO m1_path_event VALUES(?,?,?,?,?,?,?)",
                       (trade_id,"OBSERVED_M5",start.isoformat(),end.isoformat(),
                        favorable_r,adverse_r,outcome))


def path_summary(records, opened, *, ended=None):
    limits = {}
    first15 = opened+timedelta(minutes=15)
    mfe=mae=early_mfe=early_mae=None
    early_stop="UNKNOWN"
    covered_until=opened
    for start,end,favorable,adverse,outcome in records:
        start,end=datetime.fromisoformat(start),datetime.fromisoformat(end)
        if favorable is not None:
            if mfe is None or favorable>mfe["r"]:
                mfe=dict(r=favorable,start=start.isoformat(),end=end.isoformat())
            if mae is None or adverse>mae["r"]:
                mae=dict(r=adverse,start=start.isoformat(),end=end.isoformat())
            for level in LEVELS:
                if favorable>=level:
                    limits.setdefault(str(level),[start.isoformat(),end.isoformat()])
            if start>=opened and end<=first15:
                early_mfe=max(early_mfe or 0,favorable)
                early_mae=max(early_mae or 0,adverse)
        if start<=covered_until and outcome not in ("AMBIGUOUS","GAP"):
            covered_until=max(covered_until,end)
        if start>=opened and end<=first15 and outcome in ("SL","SL_AFTER_TP1"):
            early_stop="STOP"
    if early_stop=="UNKNOWN" and covered_until>=min(first15,ended or first15):
        early_stop="NO_STOP"
    return dict(mfe=mfe,mae=mae,first_observed_reach=limits,
                first_15m=dict(stop=early_stop,mfe_r=early_mfe,mae_r=early_mae,
                               complete=covered_until>=min(first15,ended or first15)))


def prune(db, now):
    db.execute("DELETE FROM m1_evaluations WHERE seen_at<?",((now-timedelta(days=5)).isoformat(),))


def report(db, since):
    evaluations=set()
    single_fail = Counter()
    primary = Counter()
    multi = Counter()
    rows=db.execute("""SELECT seen_at,symbol,candidate_id,checks,blockers FROM m1_evaluations WHERE seen_at>=?
                       AND policy='main' ORDER BY seen_at DESC,id""",(since.isoformat(),)).fetchall()
    seen=set()
    for at,symbol,cid,raw,reasons in rows:
        evaluations.add((at,symbol))
        if cid is None or cid in seen:
            continue
        seen.add(cid)
        codes=json.loads(reasons)
        if codes:
            primary[codes[0]]+=1
        failed=[k for k,v in json.loads(raw).items() if v.get("status")=="FAIL"]
        if len(failed)==1:
            single_fail.update(failed)
        elif len(failed)>1:
            multi.update(failed)
    last=db.execute("SELECT trade_id,opened_at,payload FROM m1_entry ORDER BY trade_id DESC LIMIT 1").fetchone()
    example=None
    if last:
        trade_id,opened,entry_payload=last
        outcome=db.execute("SELECT closed_at FROM v3_paper_trades WHERE id=?",(trade_id,)).fetchone()
        ended=datetime.fromisoformat(outcome[0]) if outcome and outcome[0] else None
        records=db.execute("""SELECT time_start,time_end,favorable_r,adverse_r,outcome
                                FROM m1_path_event WHERE trade_id=? AND source='OBSERVED_M5' ORDER BY time_start""",(trade_id,))
        example=dict(trade_id=trade_id,entry=json.loads(entry_payload),
                     path=path_summary(records,datetime.fromisoformat(opened),ended=ended))
    return dict(example=example,candidates=len(seen),evaluations=len(evaluations),attempts=len(rows),single_failed=dict(single_fail),
                first_veto=dict(primary),multiple_failed=dict(multi),
                paper_entry_records=db.execute("SELECT COUNT(*) FROM m1_entry WHERE opened_at>=?",
                                            (since.isoformat(),)).fetchone()[0],
                history_reviews=db.execute("SELECT COUNT(DISTINCT trade_id) FROM m1_history_review").fetchone()[0])
