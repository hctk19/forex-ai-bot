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
        paper_opened=review.get("paper_opened") is True,
        calendar_evidence=review.get("calendar_evidence",{}),
        closest_model=evidence.get("closest_model"),
        failed_checks=[k for k,v in evidence.get("checks",{}).items() if v is False],
        attempts=evidence.get("attempts",[]),automatic_change=False,profitability_verified=False)
    reports=review.get("findings") or [dict(agent="strategy",passed=False,
        reason=(review.get("blockers") or ["UNSPECIFIED_WAIT_REASON"])[0],metrics={})]
    for finding in reports:
        payload=dict(common,passed=finding["passed"],reason=finding["reason"],metrics=finding.get("metrics",{}))
        payload["research_action"]=("TRACK_ADMITTED_PAPER_OUTCOME" if common["paper_opened"]
            else "WAIT_FOR_OTHER_REVIEWERS" if finding["passed"] else "REVIEW_ACTUAL_BLOCKER")
        db.execute("INSERT OR REPLACE INTO v3_agent_research_notes VALUES(?,?,?,?,?,?,?)",
            (now.date().isoformat(),review["symbol"],strategy,finding["agent"],"EVIDENCE_REVIEW",
             now.isoformat(),json.dumps(payload,allow_nan=False)))
    db.execute("DELETE FROM v3_agent_research_notes WHERE at<?",((now-timedelta(days=5)).isoformat(),))

REASONS={
 "INSTRUMENT_INACTIVE_SESSION":"Aktif seans disinda",
 "STRATEGY_MARKET_WEEKEND":"Hafta sonu",
 "INSTRUMENT_SETUPS_NOT_CONFIRMED":"Giris teyitleri tamamlanmadi",
 "STRATEGY_EXPANSION_OR_CHASE":"Genis mum / fiyati kovalama siniri",
 "NEWS_STATUS_UNVERIFIED":"Ekonomik takvim/haber durumu dogrulanamadi",
 "HIGH_IMPACT_EVENT_WINDOW":"Yuksek etkili haber penceresi",
 "INSTRUMENT_NEWS_SOURCE_UNAVAILABLE":"Enstruman haber kaynagi dogrulanamadi",
 "INSTRUMENT_NEWS_SOURCE_STALE":"Enstruman haber kaynagi eski",
 "SPREAD_TOO_LARGE_RELATIVE_TO_STOP":"Spread / stop orani yuksek",
 "GROUP_SPREAD_THRESHOLD":"Grup spread / stop siniri",
 "GROUP_NET_RR_THRESHOLD":"Grup net RR siniri",
 "PAPER_SYMBOL_ALREADY_OPEN":"Enstrumanda acik PAPER pozisyon var",
 "INSTRUMENT_NEWS_SHOCK_WINDOW":"Ani haber riski",
}
CHECKS={
 "mtf_alignment":"M15 yon teyidi","ema_reclaim":"M5 EMA geri kazanimi",
 "h1_direction":"H1 yonu","h1_efficiency":"H1 trend verimliligi",
 "trigger_structure":"Kapanisli giris tetigi","candle_body":"Mum govdesi",
 "candle_direction":"Mum yonu","liquidity_sweep":"Likidite supurmesi",
 "two_closed_reclaims":"Iki kapanisla geri kazanim","h1_deceleration":"H1 yavaslama",
 "opposing_h1_trend":"Ters H1 trendi","reversal_trend_ceiling":"Ters islem trend siniri",
 "range_edge":"Yatay aralik kenari","net_rr":"Net risk/getiri",
 "bar_size":"Mum genisligi","extension":"Fiyati kovalama",
}
def _text(value):
    return str(value).replace("\n"," ").replace("\r"," ")

def notes_report(db):
    lines=["AJAN ARASTIRMA DEFTERI | son durum / enstruman | 5 gun"]
    try:
        rows=db.execute("SELECT at,symbol,strategy_id,agent,payload FROM v3_agent_research_notes ORDER BY at DESC LIMIT 2000").fetchall()
    except sqlite3.Error:return lines+["Henuz enstruman stratejisi notu yok."]
    latest={}
    for at,symbol,strategy,agent,raw in rows:
        item=json.loads(raw)
        group=latest.setdefault(symbol,dict(at=at,strategy=strategy,item=item,agents=[]))
        if (at,strategy)==(group["at"],group["strategy"]):
            group["agents"].append(dict(agent=agent,**item))
    # Full agent reviews get priority; a blocking role must not be hidden behind
    # dozens of generic early technical/session rejections.
    groups=sorted(latest.items(),key=lambda pair:(len(pair[1]["agents"])>1,pair[1]["at"]),reverse=True)
    lines.append(f"Gosterilen enstruman: {min(48,len(groups))} | Ajan sonucu ile son karar ayridir.")
    for index,(symbol,group) in enumerate(groups[:48]):
        item=group["item"];agents=group["agents"]
        blockers=list(dict.fromkeys(item.get("blockers",[])))
        # Earlier stored generic notes still contain the actual final blockers.
        failed=[a for a in agents if not a.get("passed")]
        if not blockers:
            blockers=list(dict.fromkeys(a["reason"] for a in failed if a.get("reason")!="SETUP_NOT_CONFIRMED"))
        model=item.get("closest_model") or item.get("setup") or "-"
        if model=="INSTRUMENT_MODELS":model="-"
        state="PAPER ACILDI" if item.get("paper_opened") else "BEKLE"
        lines.append(f"{symbol} | {state} | model={_text(model)} | UTC={group['at'][11:19]}")
        reason="; ".join(REASONS.get(b,b) for b in blockers) or "Son engel kaydi yok; neden bilinmiyor"
        lines.append("  Engel: "+_text(reason)[:100]+("..." if len(_text(reason))>100 else ""))
        checks=item.get("failed_checks",[])
        if checks:
            summary=", ".join(CHECKS.get(k,k) for k in checks)
            lines.append("  Teknik eksik: "+summary[:80]+("..." if len(summary)>80 else ""))
        elif len(agents)==1:
            lines.append("  Teknik kosul listesi yok; yukaridaki engel esas alinir.")
        if len(agents)>1 and index<3:
            passed=[a["agent"] for a in agents if a.get("passed")]
            veto=[a["agent"] for a in failed]
            lines.append("  Gecen: "+", ".join(passed)+" | Reddeden: "+(", ".join(veto) or "-"))
            lines.append("  "+("Acik PAPER pozisyon TP/SL icin takip edilir." if item.get("paper_opened")
                              else "Islem acilmadi; bu aday icin gerceklesmis sonuc toplanmaz."))
            for a in agents:
                ratio=a.get("metrics",{}).get("spread_to_stop")
                if a["agent"]=="execution" and isinstance(ratio,(int,float)):
                    lines.append(f"  Olculen spread/stop: %{ratio*100:.2f} | ust sinir: %15")
            cal=item.get("calendar_evidence",{})
            if cal:
                lines.append("  Takvim: "+_text(cal.get("status","bilinmiyor"))+
                             " | kaynak dogrulama yasi(sn): "+_text(cal.get("age_seconds") if cal.get("age_seconds") is not None else "bilinmiyor"))
    lines.append("Kuralli ajanlar; not yazmak otomatik ogrenme veya parametre degisikligi degildir.")
    return lines+["Kod, esik veya risk otomatik degistirilmez; acik pozisyon gecmisi silinmez."]

def profiles_report():
    lines=["48 AYRI ENSTRUMAN PROFILI | instrument_v1 | PAPER HIPOTEZLERI"]
    for p in INSTRUMENT_PROFILES.values():
        lines.append(f"{p.symbol}: {','.join(p.playbooks)}")
        lines.append(f"  SL {p.stop_floor}-{p.stop_ceiling} ATR | RR>={p.minimum_rr} | pencere={p.breakout_lookback}/{p.pullback_lookback} | {','.join(p.sessions)} | {p.fingerprint[:8]}")
    return lines+["Basari veya karlilik dogrulanmis degildir. Her model kendi ileri demo sonuclariyla izlenir."]
