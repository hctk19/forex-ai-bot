"""Independent forward observations. Never mutate a PAPER position."""
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import pandas as pd
from .v6_quant import clean,panel,simulate,EXITS

LOG = logging.getLogger(__name__)


def _prices(bars,spread):
    return clean(pd.DataFrame([(b.open,b.high,b.low,b.close,spread) for b in bars],
                 columns=["open","high","low","close","spread"],
                 index=[b.timestamp for b in bars]))


def run(db, feeds, now):
    db.execute("""CREATE TABLE IF NOT EXISTS v66 (
        symbol TEXT, bar INTEGER, seen INTEGER, provider TEXT, rule TEXT, regime TEXT,
        side INTEGER, atr REAL, spread REAL, risk TEXT, features TEXT, state TEXT,
        outcome TEXT, PRIMARY KEY(symbol,bar,rule))""")
    db.execute("CREATE INDEX IF NOT EXISTS v66_state ON v66(state)")
    db.execute("CREATE INDEX IF NOT EXISTS v66_time ON v66(seen)")
    data,counts = {},Counter()
    stamp = int(now.timestamp())
    def veto(reason):
        counts["data_veto"]+=1
        counts[reason]+=1

    for symbol,(provider,bars,q,news) in feeds.items():
        try:
            if q and q.get("entry_veto"):
                veto("market_veto")
                continue
            if not q or not all(k in q for k in ("bid","ask","quote_at")):
                veto("missing_quote")
                continue
            bid,ask=float(q["bid"]),float(q["ask"])
            spread = ask-bid
            if not (0<bid<ask and math.isfinite(ask)):
                veto("invalid_spread")
                continue
            at = datetime.fromisoformat(q["quote_at"])
            age = (now-at).total_seconds()
            if not 0<=age<=120:
                veto("future_quote" if age<0 else "stale_quote")
                continue
            if len(bars)<64:
                veto("short_history")
                continue
            age = stamp-bars[-1].timestamp.timestamp()
            if not 300<=age<600:
                veto("unclosed_bar" if age<300 else "stale_bar")
                continue
            frame = _prices(bars,spread)
            if abs((ask+bid)/2/frame.close.iloc[-1]-1)>.03:
                veto("price_scale")
                continue
            data[symbol] = frame
        except (ValueError,KeyError,TypeError,IndexError,AttributeError,OverflowError):
            veto("invalid_input")
    for sym,bar,seen,src,rule,side,atr,spread in db.execute(
            "SELECT symbol,bar,seen,provider,rule,side,atr,spread FROM v66 WHERE state='OPEN' AND seen<=?",
            (stamp-7200,)).fetchall():
        start = (seen//300+1)*300
        if stamp<start+7200:
            continue
        result = {}
        state = "GAP"
        # An existing observation uses its frozen spread, never today's quote.
        reason = "path_missing_feed"
        if sym in feeds and str(feeds[sym][0])==src:
            reason = "path_incomplete"
            try:
                index = pd.date_range(pd.Timestamp(start,unit="s",tz="UTC"),periods=24,freq="5min")
                bars = [b for b in feeds[sym][1] if start<=b.timestamp.timestamp()<start+7200]
                if len(bars)==24:
                    path = _prices(bars,spread)
                    if path.index.equals(index) or (path.index==index).all():
                        result = {p:simulate(path.to_numpy(),side,atr,p,spread*.1) for p in EXITS}
                        state = "AMBIGUOUS" if None in result.values() else "MODEL_ONLY"
            except (ValueError,KeyError,TypeError,IndexError,AttributeError,OverflowError):
                reason = "path_invalid"
        elif sym in feeds:
            reason = "path_source_changed"
        if state=="GAP":
            counts[reason]+=1
            if stamp<start+10800:
                counts["pending_path"]+=1
                continue
        db.execute("UPDATE v66 SET state=?,outcome=? WHERE symbol=? AND bar=? AND rule=?",
                   (state,json.dumps(result,allow_nan=False),sym,bar,rule))
        counts[state]+=1
    from .v68_models import cost_band
    for sym,f in panel(data).items():
        src,bars,q,news = feeds[sym]
        row = f.iloc[-1]
        if not row.valid:
            counts["continuity_veto"]+=1
            continue
        spread = float(data[sym].spread.iloc[-1])
        band = cost_band(spread,float(row.atr))
        counts["spread_"+band]+=1
        for rule in f.columns[4:]:
            side = int(row[rule])
            if not side:
                continue
            from .v51_reference import configured
            entry = float(q["ask"] if side==1 else q["bid"])
            risk = configured(db,SimpleNamespace(symbol=sym,side="BUY" if side==1 else "SELL",
                entry=entry,stop=entry-side*1.5*row.atr,target=entry+side*3*row.atr,
                estimated_slippage=spread*.1,equity=float(os.getenv("V3_DEMO_EQUITY","1000"))),
                q["quote_at"])
            evidence = dict(spread_atr=spread/float(row.atr),cost_band=band,ret=row.ret,quote_at=q["quote_at"],entry_reference=entry,
                            news=news,contract=risk,spread_model="CONSTANT",approved=False)
            added = db.execute("INSERT OR IGNORE INTO v66 VALUES(?,?,?,?,?,?,?,?,?,?,?,'OPEN',NULL)",
                (sym,int(f.index[-1].timestamp()),stamp,str(src),rule,row.regime,side,float(row.atr),
                 spread,"CONFIGURED" if risk and risk.get("stop_usd") else "UNKNOWN",
                 json.dumps(evidence,default=str,allow_nan=False))).rowcount
            counts["new"]+=added
    counts["input"]=len(feeds)
    counts["usable"]=len(data)
    return dict(counts)


def summary(path,start,end):
    from .phase3_entry import VERSION
    file = Path(path).with_name(VERSION+".sqlite3")
    if not file.exists():
        return ""
    try:
        with closing(sqlite3.connect(file.as_uri()+"?mode=ro",uri=True,timeout=.2)) as db:
            rows = db.execute("SELECT symbol,state,risk,outcome FROM v66 WHERE seen>=? AND seen<?",
                              (int(start.timestamp()),int(end.timestamp()))).fetchall()
        if not rows:
            return ""
        states = Counter(r[1] for r in rows)
        by_symbol = Counter()
        for symbol,state,_,outcome in rows:
            if state=="MODEL_ONLY":
                by_symbol[symbol]+=json.loads(outcome)["fixed"]
        detail = ", ".join(f"{k} {v:+.1f}R" for k,v in sorted(by_symbol.items())[:5])
        return (f"\nV6.6 araştırma · {len(rows)} aday · açık {states['OPEN']} · "
                f"model {states['MODEL_ONLY']} · eksik/belirsiz {states['GAP']+states['AMBIGUOUS']} · "
                f"risk bilinmiyor {sum(r[2]=='UNKNOWN' for r in rows)} · geçiş kapalı"
                f"\nSabit çıkış, örtüşen adaylar {detail or '—'}")
    except (sqlite3.Error,ValueError,KeyError,TypeError):
        return ""
