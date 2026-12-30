"""Read-only PAPER ledger evidence. Never changes historic outcomes or promotes models."""
from collections import Counter, defaultdict
from datetime import datetime
import json
import math


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def table(db, name):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v6_fill_evidence(
        trade_id INTEGER, bar_at TEXT, payload TEXT NOT NULL,
        PRIMARY KEY(trade_id,bar_at))""")


def record_fill(db, trade_id, bar, source, adjusted, *, reason, fill, partial_before, status):
    # Capture the observed input, not a price reconstructed from recorded R.
    data = dict(source=source, raw=[bar.open,bar.high,bar.low,bar.close],
                executable_model=[adjusted.open,adjusted.high,adjusted.low,adjusted.close],
                reason=reason,fill=fill,partial_before=partial_before,status=status)
    db.execute("INSERT OR IGNORE INTO v6_fill_evidence VALUES(?,?,?)",
               (trade_id,bar.timestamp.isoformat(),json.dumps(data,allow_nan=False)))


def audit_main(db):
    cols = "id,symbol,side,opened_at,closed_at,entry,original_stop,tp1,tp2,partial,friction,net_r,status"
    result = []
    has_fill = table(db,"v6_fill_evidence")
    for row in db.execute(f"SELECT {cols} FROM v3_paper_trades ORDER BY id"):
        r = dict(zip(cols.split(","),row))
        state = r["status"]
        item = dict(id=r["id"],symbol=r["symbol"],status=state, classification="UNRESOLVED",
                    net_r=r["net_r"] if finite(r["net_r"]) else None,broker_verified=False)
        if state != "CLOSED":
            result.append(item)
            continue
        try:
            start,end=(datetime.fromisoformat(r[k]) for k in ("opened_at","closed_at"))
            if start.utcoffset() is None or end.utcoffset() is None or end<start:
                raise ValueError("timestamp")
            if r["side"] not in ("BUY","SELL") or not all(finite(r[k]) for k in
                    ("entry","original_stop","tp1","friction","net_r")):
                raise ValueError("numeric")
            sign=1 if r["side"]=="BUY" else -1
            risk=sign*(r["entry"]-r["original_stop"])+r["friction"]
            if risk<=0 or sign*(r["entry"]-r["original_stop"])<=0 or r["friction"]<0:
                raise ValueError("risk")
            evidence=db.execute("SELECT payload FROM v6_fill_evidence WHERE trade_id=? ORDER BY bar_at DESC LIMIT 1",(r["id"],)).fetchone() if has_fill else None
            if not evidence:
                item["classification"]="HISTORICAL_MODEL_ONLY"
            else:
                e=json.loads(evidence[0])
                if e["status"]!="CLOSED" or not finite(e["fill"]):
                    raise ValueError("terminal_evidence")
                calculated=(sign*(e["fill"]-r["entry"])-r["friction"])/risk
                if e["partial_before"]:
                    calculated=.5*calculated+.5*(sign*(r["tp1"]-r["entry"])-r["friction"])/risk
                item.update(recalculated_r=calculated,source=e["source"],
                            classification="MODEL_RECONCILED" if math.isclose(calculated,r["net_r"],rel_tol=1e-9,abs_tol=1e-9) else "INCONSISTENT")
        except (ValueError,TypeError,KeyError,OverflowError):
            item["classification"]="INCONSISTENT"
        result.append(item)
    return result


def audit_shadow(db):
    """Separate experiment lanes; concentration test, not proof of executable profit."""
    if not table(db,"v5_forward"):
        return {}
    lanes=defaultdict(lambda:dict(states=Counter(),risks=Counter(),by_symbol=defaultdict(list), qualified_closed=0,invalid=0))
    for lane,symbol,state,value,payload in db.execute("SELECT lane,symbol,status,net_r,payload FROM v5_forward"):
        b=lanes[lane];b["states"][state]+=1
        try:
            p=json.loads(payload);b["risks"][p["risk"]["status"]]+=1
            if state=="CLOSED":
                if not finite(value):
                    raise ValueError("invalid R")
                b["by_symbol"][symbol].append(value)
                b["qualified_closed"]+=int(p.get("eligible") is True and p["risk"]["status"]=="PASS")
        except (ValueError,TypeError,KeyError):
            b["invalid"]+=1
    result={}
    for lane,b in lanes.items():
        totals={s:math.fsum(v) for s,v in b["by_symbol"].items()}
        top=sorted(totals,key=totals.get,reverse=True)[:2]
        total=math.fsum(totals.values())
        result[lane]=dict(states=dict(b["states"]),risks=dict(b["risks"]),qualified_closed=b["qualified_closed"],
                          invalid=b["invalid"],total_r=total,top_two={s:totals[s] for s in top},
                          excluding_top_two_r=math.fsum(v for s,v in totals.items() if s not in top),
                          excluding_energy_pair_r=math.fsum(v for s,v in totals.items() if s not in {"WTI","BRENT"}),
                          broker_verified=False)
    return result
