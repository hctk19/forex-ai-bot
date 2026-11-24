"""Actual PAPER activity and independent strategy sub-gates; read-only reports."""
from collections import Counter
from datetime import timedelta
import json
import sqlite3

def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_family_diagnostics(
        id INTEGER PRIMARY KEY,at TEXT NOT NULL,symbol TEXT NOT NULL,
        market_group TEXT NOT NULL,strategy_id TEXT NOT NULL,decision TEXT NOT NULL,
        opened INTEGER NOT NULL,blockers TEXT NOT NULL,checks TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS v3_family_diagnostic_time ON v3_family_diagnostics(at)")

def record(db,review,now):
    if not str(review.get("strategy_id","")).startswith(("family_v","instrument_v1_")):
        return
    checks=(review.get("strategy_evidence") or {}).get("checks",{})
    checks={k:v for k,v in checks.items() if isinstance(k,str) and (v is None or type(v) is bool)}
    db.execute("INSERT INTO v3_family_diagnostics(at,symbol,market_group,strategy_id,decision,opened,blockers,checks) VALUES(?,?,?,?,?,?,?,?)",
        (now.isoformat(),review["symbol"],review.get("market_group","unknown"),
         review["strategy_id"],review["decision"],int(bool(review.get("paper_opened"))),
         json.dumps(review.get("blockers",[])),json.dumps(checks)))
    db.execute("DELETE FROM v3_family_diagnostics WHERE at<?",((now-timedelta(days=5)).isoformat(),))

def summary(db,now,hours=24):
    since=(now-timedelta(hours=hours)).isoformat()
    end=now.isoformat()
    rows=[]
    try:
        rows=db.execute("SELECT at,market_group,blockers,checks FROM v3_family_diagnostics WHERE at>=? AND at<=? ORDER BY at,id LIMIT 72001",(since,end)).fetchall()
    except sqlite3.OperationalError:
        pass
    capped=len(rows)>72000;rows=rows[:72000]
    groups={}
    for at,group,blockers,checks in rows:
        g=groups.setdefault(group,dict(evaluations=0,blockers=Counter(),failed_checks=Counter()))
        g["evaluations"]+=1
        g["blockers"].update(json.loads(blockers))
        g["failed_checks"].update(k for k,v in json.loads(checks).items() if v is False)
    groups={k:dict(evaluations=g["evaluations"],
        blockers=dict(g["blockers"].most_common(5)),
        failed_checks=dict(g["failed_checks"].most_common(8))) for k,g in groups.items()}
    try:
        opened=db.execute("SELECT COUNT(*) FROM v3_paper_trades WHERE opened_at>=? AND opened_at<=?",(since,end)).fetchone()[0]
        active=db.execute("SELECT COUNT(*) FROM v3_paper_trades WHERE status IN ('OPEN','TRACKING')").fetchone()[0]
        sent=db.execute("SELECT COUNT(*) FROM v3_paper_notifications WHERE status='SENT' AND sent_at>=? AND sent_at<=?",(since,end)).fetchone()[0]
        recent=db.execute("SELECT id,symbol,side,opened_at,status FROM v3_paper_trades WHERE opened_at>=? AND opened_at<=? ORDER BY id DESC LIMIT 5",(since,end)).fetchall()
    except sqlite3.OperationalError:
        opened=active=sent=None;recent=[]
    return dict(window_hours=hours,paper_opened=opened,paper_active=active,
        paper_telegram_sent=sent,evaluations=len(rows),capped=capped,groups=groups,
        observed_start=rows[0][0] if rows else None,observed_end=rows[-1][0] if rows else None,
        recent=[dict(id=r[0],symbol=r[1],side=r[2],opened_at=r[3],status=r[4]) for r in recent])

LABELS=dict(h1_direction="H1 yonu",mtf_alignment="H1/M15 uyumu",h1_efficiency="H1 trend verimliligi",
    pullback_touch="EMA geri cekilmesi",trigger_break="Giris kirilim teyidi",
    candle_direction="Mum yonu",candle_body="Mum govde teyidi",bar_size="Mum buyuklugu",
    extension="Fiyatin uzaklasmasi",index_session_window="Endeks giris saat araligi",
    opening_range_data="Acilis araligi mum verisi",breakout_close="Kirilim kapanisi",
    retest="Geri test",hold_level="Seviye uzerinde/altinda tutunma",
    direction="Yon",regime_confirmation="Rejim/supurme teyidi")

def report(db,now):
    s=summary(db,now)
    lines=[f"GERCEK PAPER HAREKETI | son {s['window_hours']} saat",
        f"Acilan={s['paper_opened']} | aktif={s['paper_active']} | Telegram basarili={s['paper_telegram_sent']}"]
    for r in s["recent"]:
        lines.append(f"#{r['id']} {r['symbol']} {r['side']} | {r['status']} | acilis UTC={r['opened_at']}")
    if not s["evaluations"]:
        lines.append("Ayrintili kosul kaydi henuz yok; gecmise donuk neden uydurulmaz.")
    else:
        lines.append(f"Kosul gozlem donemi UTC: {s['observed_start']} -> {s['observed_end']}")
    for group,g in s["groups"].items():
        lines.append(f"{group}: degerlendirme={g['evaluations']} | engeller="+", ".join(f"{k}:{v}" for k,v in g["blockers"].items()))
        if g["failed_checks"]:
            lines.append("Saglanmayan kosullar: "+", ".join(f"{LABELS.get(k,k)}:{v}" for k,v in g["failed_checks"].items()))
    lines.append("Sayilar tarama tekrarlarini icerir; bagimsiz islem sayisi veya basari orani degildir.")
    if s["capped"]: lines.append("72000 degerlendirme siniri; donemin tamami temsil edilmeyebilir.")
    return lines
