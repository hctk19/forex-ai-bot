"""Bounded research notes and latest news contexts, separate from position history."""
from datetime import timedelta
import json,sqlite3
from .instrument_profiles import INSTRUMENT_PROFILES

def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS v3_instrument_news(symbol TEXT PRIMARY KEY,at TEXT NOT NULL,payload TEXT NOT NULL)")
    db.execute("""CREATE TABLE IF NOT EXISTS v3_agent_research_notes(
        day TEXT,symbol TEXT,strategy_id TEXT,agent TEXT,topic TEXT,at TEXT,payload TEXT,
        PRIMARY KEY(day,symbol,strategy_id,agent,topic))""")

def record_news(db,context,now):
    db.execute("INSERT OR REPLACE INTO v3_instrument_news VALUES(?,?,?)",
               (context["symbol"],now.isoformat(),json.dumps(context,allow_nan=False)))

def record_review(db,review,now):
    strategy=review.get("strategy_id","")
    if not strategy.startswith("instrument_v1_"):return
    evidence=review.get("strategy_evidence",{})
    common=dict(decision=review["decision"],blockers=review.get("blockers",[]),
        profile_fingerprint=evidence.get("profile_fingerprint"),setup=evidence.get("setup"),
        failed_checks=[k for k,v in evidence.get("checks",{}).items() if v is False],
        attempts=evidence.get("attempts",[]),automatic_change=False,profitability_verified=False)
    reports=review.get("findings") or [dict(agent="strategy",passed=False,reason="SETUP_NOT_CONFIRMED",metrics={})]
    for finding in reports:
        payload=dict(common,passed=finding["passed"],reason=finding["reason"],metrics=finding.get("metrics",{}))
        payload["research_action"]=("COLLECT_MATCHED_FORWARD_OUTCOMES" if finding["passed"]
                                    else "REVIEW_FAILED_EVIDENCE_WITHOUT_LOWERING_LIVE_GATES")
        db.execute("INSERT OR REPLACE INTO v3_agent_research_notes VALUES(?,?,?,?,?,?,?)",
            (now.date().isoformat(),review["symbol"],strategy,finding["agent"],"EVIDENCE_REVIEW",
             now.isoformat(),json.dumps(payload,allow_nan=False)))
    db.execute("DELETE FROM v3_agent_research_notes WHERE at<?",((now-timedelta(days=5)).isoformat(),))

def notes_report(db):
    lines=["AJAN ARASTIRMA DEFTERI | ayni gun/model/ajan notu guncellenir | 5 gun"]
    try:
        rows=db.execute("SELECT at,symbol,strategy_id,agent,payload FROM v3_agent_research_notes ORDER BY at DESC LIMIT 32").fetchall()
    except sqlite3.Error:return lines+["Henuz enstruman stratejisi notu yok."]
    for at,symbol,strategy,agent,raw in rows:
        item=json.loads(raw)
        lines.append(f"{at} | {symbol} | {agent}: {item['reason']} | {item['decision']} | {strategy}")
        lines.append("  Eksik: "+",".join(item["failed_checks"])+" | arastirma: "+item["research_action"])
    return lines+["Kod, esik veya risk otomatik degistirilmez; acik pozisyon gecmisi silinmez."]

def profiles_report():
    lines=["48 AYRI ENSTRUMAN PROFILI | instrument_v1 | PAPER HIPOTEZLERI"]
    for p in INSTRUMENT_PROFILES.values():
        lines.append(f"{p.symbol}: {','.join(p.playbooks)}")
        lines.append(f"  SL {p.stop_floor}-{p.stop_ceiling} ATR | RR>={p.minimum_rr} | pencere={p.breakout_lookback}/{p.pullback_lookback} | {','.join(p.sessions)} | {p.fingerprint[:8]}")
    return lines+["Basari veya karlilik dogrulanmis degildir. Her model kendi ileri demo sonuclariyla izlenir."]
