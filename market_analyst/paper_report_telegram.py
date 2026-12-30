"""Scheduled PAPER summaries over the existing Telegram transport."""
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from .quiet_hours import quiet_seconds

LOG = logging.getLogger(__name__)
ISTANBUL = ZoneInfo("Europe/Istanbul")
FLAG = "PAPER_REPORTS_TELEGRAM_ENABLED"
FOUR_HOURS = timedelta(hours=4)


def enabled():
    return all(os.getenv(key, "").lower() == "true"
               for key in (FLAG, "V2_TELEGRAM_ENABLED"))


def _previous_weekday(day):
    day -= timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _last_window(local):
    boundary = local.replace(hour=local.hour // 4 * 4, minute=0, second=0, microsecond=0)
    start = boundary - FOUR_HOURS
    if start.weekday() >= 5:
        start = datetime.combine(_previous_weekday(local.date()), time(20), ISTANBUL)
    return start, start + FOUR_HOURS


def _r(value):
    return f"{value:+.2f}R" if value is not None else "—"


def _stop(metric):
    if not metric["measured"]:
        return "ölçülemeyen=" + str(metric["unknown"])
    return f"{metric['stops']}/{metric['measured']} | ölçülemeyen={metric['unknown']}"


def _v51_lines(trial):
    counts, selected = trial["counts"], trial["eligible"]
    hold = selected["independent"]
    rate = f"%{hold['win_rate_pct']:.1f}" if hold["n"] else "—"
    pf = f"{hold['profit_factor']:.2f}" if hold["profit_factor"] is not None else "—"
    status = ("yetersiz örneklem" if selected["insufficient_sample"] else
              ("gözlenen oran %70 üstü" if selected["observed_goal_met"] else "oran hedefi karşılanmadı"))
    return [
        f"V5.1 gölge · birikimli | {counts.get('enrolled', 0)} giriş, "
        f"{counts.get('spread_ok', 0)} spread uygun, {counts.get('eligible', 0)} ikisi de uygun",
        f"0,01 lot risk bilinmiyor {trial['risk'].get('UNKNOWN', 0)} | "
        f"bunlardan USD tahmini {counts.get('public_usd_estimates', 0)} | tüm girişlerde belirsiz {counts.get('unresolved', 0)}",
        f"Kontrol {trial['control']['n']} kapanış ort. {_r(trial['control']['mean_r'])} | "
        f"spread {trial['spread']['n']} ort. {_r(trial['spread']['mean_r'])}",
        f"Risk ve spread uygun {selected['n']} kapanış ort. {_r(selected['mean_r'])} | "
        f"ana sisteme ek {trial['extra']['n']} ort. {_r(trial['extra']['mean_r'])}",
        f"İlk {selected['first']['n']}/20 + {selected['forward']['n']}/20 | "
        f"bağımsız {hold['n']}/100, {rate}, ort. {_r(hold['mean_r'])}, KF {pf} | {status}",
    ]


def fund_lines(report):
    lines=[]
    for key,title in (("fund","Gün"),("fund_week","Hafta Pzt–Cum")):
        row=report.get(key)
        if not row:
            continue
        lines.append(f"V5.7 gölge · {title} | {row['opened']} açılış | {row['ambiguous']} belirsiz"
                     f" | USD bilinmeyen {row['risk'].get('UNKNOWN',0)}")
        for name,label in (("control","V5.3"),("model","Portföy R"),("qualified","Risk onaylı"),("warned","Uyarılı")):
            m=row[name]
            lines.append(f"{label} n={m['n']} " + (_r(m["total_r"]) if m["n"] else "—"))
        m=row["model"]
        profit=f"{m['profit_factor']:.2f}" if m["profit_factor"] is not None else "—"
        lines.append(f"Portföy PF {profit} | düşüş {m['max_drawdown_r']:.2f}R | "
                     f"birikimli 20/20/100 " + "/".join(map(str,m["validation"])))
        parts=[f"{k} n={a['n']} {_r(a['delta_r'])}" for k,a in row["paired"].items() if a["n"]]
        if parts:
            lines.append("Eşleşmiş toplam fark " + " · ".join(parts))
        lines.append(f"Stop sonrası dönüş {row['post'].get('RECLAIMED_ENTRY',0)}/"
                     f"{sum(v for k,v in row['post'].items() if k!='UNKNOWN')} | karar için yetersiz örneklem")
    return lines


def _daily_text(report):
    paper, extra, candidates = (report[k] for k in ("paper", "extra_shadow", "candidates"))
    sample = report["entry_validation"]
    pf = f"{paper['profit_factor']:.2f}" if paper["profit_factor"] is not None else "—"
    lines = [f"📋 PAPER günlük rapor · {report['day']} TSİ",
             f"Aday: {candidates['unique_candidates'] if candidates['unique_candidates'] is not None else 'veri yok'}",
             f"Ana paper: {paper['opened']} açılış, {paper['closed']} kesin kapanış | {_r(paper['total_r'])}",
             f"Kâr faktörü: {pf} | Maksimum düşüş: {paper['max_drawdown_r']:.2f}R | Belirsiz: {paper['ambiguous']}",
             f"İlk 15 dk stop (M5): {_stop(paper['early_stop_m5'])}",
             f"Ek gölge: {extra['opened']} açılış, {extra['closed']} kesin kapanış | ortalama {_r(extra['mean_r'])}",
             f"Gölge doğrulama | ilk {sample['first']['closed']}/20 {_r(sample['first'].get('total_r'))}"
             f" | bağımsız {sample['forward']['closed']}/20 {_r(sample['forward'].get('total_r'))}"]
    if sample.get("status") == "CRITERIA_NOT_MET":
        lines.append("Gölge giriş ölçütü sağlanmadı.")
    elif sample.get("status") != "REVIEW_ELIGIBLE":
        lines.append("Gölge giriş için yetersiz örneklem.")
    trial = report.get("spread_stop_v1")
    if trial and any(trial[k]["opened"] for k in ("keep", "skip")):
        kept, skipped = trial["keep"], trial["skip"]
        verdict = trial["validation"]["status"]
        label = {"INSUFFICIENT_SAMPLE": "yetersiz örneklem", "CRITERIA_NOT_MET": "ölçüt sağlanmadı",
                 "REVIEW_ELIGIBLE": "incelemeye hazır"}[verdict]
        lines.append(f"Gölge spread/stop · birikimli | geçen {kept['closed']} kapanış ort. {_r(kept['mean_r'])}"
                     f" | elenecek {skipped['closed']} kapanış ort. {_r(skipped['mean_r'])} | {label}")
    trial = report.get("v51")
    if trial:
        lines.extend(_v51_lines(trial))
    names = dict(forex="Forex", indices="Endeks", energy="Enerji", metals="Metal")
    for key, row in report.get("families", {}).items():
        a, m, x = (row[k] for k in ("candidates", "paper", "extra_shadow"))
        if a["unique_candidates"] is None and not any((m["opened"], m["closed"], x["opened"], x["closed"])):
            continue
        lines.append(f"{names.get(key, key)} | aday {a['unique_candidates'] if a['unique_candidates'] is not None else '—'}"
                     f" | ana {m['opened']} açılış, {_r(m['total_r'])} | ek {x['opened']} açılış")
    for label, key in (("Ana veto", "baseline_vetoes"), ("Gölge veto", "shadow_vetoes")):
        if candidates.get(key):
            parts = ", ".join(f"{reason} ×{count}" for reason, count in Counter(candidates[key]).most_common(4))
            lines.append(f"{label}: {parts}")
    lines.extend(fund_lines(report))
    return "\n".join(lines)


def _forward_lines(db, bounds):
    from .v5_forward import WATCH, PROFILE, SETUP
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v5_forward'").fetchone():
        return []
    lines = []
    for lane, title in ((WATCH, "V5.2 geri test"), (PROFILE, "V5.3 pencere"), (SETUP, "V5.3 giriş")):
        opened = unknown = ambiguous = 0
        results = []
        for start, end, state, net, raw in db.execute("""
                SELECT opened,closed,status,net_r,payload FROM v5_forward WHERE lane=?
                AND ((opened>=? AND opened<?) OR (closed>=? AND closed<?))""", (lane,*bounds,*bounds)):
            if bounds[0] <= start < bounds[1]:
                opened += 1
                unknown += json.loads(raw)["risk"]["status"] == "UNKNOWN"
            if end and bounds[0] <= end < bounds[1]:
                if state == "CLOSED" and net is not None:
                    results.append(net)
                else:
                    ambiguous += 1
        if lane == SETUP and not (opened or results or ambiguous):
            continue
        total = _r(sum(results)) if results else "—"
        lines.append(f"{title} | {opened} açılış, {unknown} risk bilinmiyor | "
                     f"{len(results)} kesin, {total} | {ambiguous} belirsiz")
    return lines + ["V5 deneyleri ayrı izlenir, aynı girişler örtüşebilir. Örneklem sınırlı."]


def _risk_label(raw):
    try:
        risk = json.loads(raw)["risk"]
        public = risk.get("scenario")
        amounts = public or risk
        label = "IG tahmini, onaysız" if public else "demo modeli"
        if amounts.get("stop_usd") is None or amounts.get("target_usd") is None:
            return " | 0,01 lot USD bilinmiyor"
        return (f" | 0,01 lot {label} SL −${amounts['stop_usd']:.2f}"
                f" TP +${amounts['target_usd']:.2f}")
    except (TypeError, ValueError, KeyError, AttributeError):
        return " | 0,01 lot USD bilinmiyor"


def _shadow_text(path, start, end):
    from .phase3_entry import VERSION
    shadow = Path(path).with_name(VERSION + ".sqlite3").resolve()
    lines = [f"🔎 Gölge PAPER · {start:%d.%m %H:%M}–{end:%d.%m %H:%M} TSİ"]
    if not shadow.is_file():
        return "\n".join(lines + ["Bu aralık için gölge kayıtlarına ulaşılamadı."])
    bounds = (start.astimezone(UTC).isoformat(), end.astimezone(UTC).isoformat())
    with closing(sqlite3.connect(shadow.as_uri()+"?mode=ro", uri=True, timeout=3)) as db:
        rows = db.execute("""SELECT t.id,t.symbol,t.side,t.opened_at,t.closed_at,t.status,t.net_r,
                                  t.entry,t.original_stop,t.tp1,p.baseline_open
            FROM v3_paper_trades t JOIN phase3_pairs p ON p.trade_id=t.id
            WHERE (t.opened_at>=? AND t.opened_at<?) OR (t.closed_at>=? AND t.closed_at<?)
            ORDER BY t.opened_at,t.id""", (*bounds, *bounds)).fetchall()
        candidates = db.execute("""SELECT COUNT(*) FROM phase3_pairs
                 WHERE seen_at>=? AND seen_at<?""", bounds).fetchone()[0]
        labels = {}
        try:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='v51_paper'").fetchone():
                labels = {tid:_risk_label(raw) for tid,raw in db.execute("""
                    SELECT v.trade_id,v.payload FROM v51_paper v
                    JOIN v3_paper_trades t ON t.id=v.trade_id
                    WHERE t.opened_at>=? AND t.opened_at<?""", bounds)}
            forward_lines = _forward_lines(db, bounds)
        except (sqlite3.Error, KeyError, ValueError, TypeError):
            LOG.exception("PAPER_V5_WINDOW_REPORT_ERROR")
            forward_lines = ["V5 deney sonuçları okunamadı."]
    events = []
    opens = closes = ambiguous = 0
    for tid, symbol, side, opened, closed, status, result, entry, stop, target, baseline in rows:
        if bounds[0] <= opened < bounds[1]:
            opens += 1
            label = {0: "ek aday", 1: "ana paper da açtı"}.get(baseline, "ana karar teyitsiz")
            events.append((opened, f"#{tid} {symbol} {side} açıldı ({label})"
                           f" | giriş {entry:.7g} | SL {stop:.7g} | TP {target:.7g}{labels.get(tid, '')}"))
        if closed and bounds[0] <= closed < bounds[1]:
            definite = status == "CLOSED" and result is not None
            closes += definite
            ambiguous += not definite
            events.append((closed, f"#{tid} {symbol} {side} "
                           + (f"kapandı | {_r(result)}" if definite else "belirsiz kapanış")))
    lines.append(f"{candidates} kayıtlı aday | {opens} açılış | {closes} kesin kapanış | {ambiguous} belirsiz")
    lines.extend(forward_lines)
    for stamp, event in sorted(events):
        local = datetime.fromisoformat(stamp).astimezone(ISTANBUL)
        lines.append(f"{local:%H:%M} {event}")
    return "\n".join(lines)


def _claim_and_deliver(db, key, now, build, notify):
    if db.execute("SELECT 1 FROM paper_report_telegram WHERE report_key=?", (key,)).fetchone():
        return
    message = build()
    with db:
        claimed = db.execute("INSERT OR IGNORE INTO paper_report_telegram VALUES(?,?,'SENDING')",
                             (key, now.isoformat())).rowcount
    if not claimed:
        return
    delivered = False
    try:
        delivered = notify(message, symbol="PAPER_REPORT", decision="PAPER_REPORT") is True
    except Exception:
        LOG.exception("PAPER_REPORT_TELEGRAM_EXCEPTION | key=%s", key)
    with db:
        db.execute("UPDATE paper_report_telegram SET status=? WHERE report_key=?",
                   ("SENT" if delivered else "UNCONFIRMED", key))
    LOG.info("PAPER_REPORT_TELEGRAM | key=%s | sent=%s", key, delivered)


def _with_quant(text,path,start,end):
    try:
        from .v6_forward import summary
        extra = summary(Path(path).resolve(),start,end)
        if len((text+extra).encode("utf-16-le"))<=8000:
            return text+extra
    except Exception:
        LOG.exception("V66_REPORT_FAILED")
    return text


def publish(path, now, notify):
    """One summary per finished window and one archived daily report per date."""
    if not enabled() or quiet_seconds(now):
        return
    local = now.astimezone(ISTANBUL)
    start, end = _last_window(local)
    day = _previous_weekday(local.date()).isoformat()
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS paper_report_telegram (
            report_key TEXT PRIMARY KEY, attempted_at TEXT NOT NULL, status TEXT NOT NULL)""")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='phase5_daily_reports'").fetchone():
            row = db.execute("""SELECT payload FROM phase5_daily_reports
                              WHERE kind='FINAL' AND day=?""", (day,)).fetchone()
            if row:
                _claim_and_deliver(db, "DAILY:"+day, now, lambda: _with_quant(
                    _daily_text(json.loads(row[0])),path,datetime.fromisoformat(day).replace(tzinfo=ISTANBUL),
                    datetime.fromisoformat(day).replace(tzinfo=ISTANBUL)+timedelta(days=1)), notify)
        _claim_and_deliver(db, "SHADOW:"+start.isoformat(), now, lambda: _with_quant(_shadow_text(path, start, end),path,start,end), notify)
