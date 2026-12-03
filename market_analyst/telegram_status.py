"""Read-only Telegram paper status commands; no trading or settings authority."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from .storage_codec import loads as stored_json_loads
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

LOG=logging.getLogger(__name__)
COMMANDS={'/saglayicilar','/girisdeneyleri','/ajantoplanti','/arastirma','/saglik','/profiller','/haberler','/ajannotlari','/nedenyok','/durum','/pozisyonlar','/veri','/ajanlar','/piyasalar','/adaylar','/kayiplar','/deneyler','/hareketler','/basari','/stratejiler','/maliyetler','/cikislar'}

def authorized_command(update, chat_id, now):
    message=update.get('message') or {}
    if str((message.get('chat') or {}).get('id')) != str(chat_id):
        return None
    if (message.get('from') or {}).get('is_bot') or message.get('forward_origin'):
        return None
    try:
        if not 0 <= now-float(message['date']) <= 300:
            return None
    except (KeyError,TypeError,ValueError):
        return None
    text=message.get('text')
    if not isinstance(text,str) or len(text.split()) != 1:
        return None
    command=text.strip().lower()
    return command if command in COMMANDS else None

def status_text(path, command, *, now=None):
    now=now or datetime.now(UTC)
    if command not in COMMANDS:
        raise ValueError('Unsupported status command')
    header='FOREX V3 | PAPER / DEMO\n'
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            db.row_factory=sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            scan=db.execute('SELECT at,payload FROM v3_market_group_scans ORDER BY id DESC LIMIT 1').fetchone()
            freshness='Tarama kaydi yok; durum dogrulanamiyor.'
            payload={}
            if scan:
                stamp=datetime.fromisoformat(scan['at'])
                age=(now-stamp).total_seconds()
                freshness=f"Son tarama (UTC): {scan['at']} | yas: {int(age)} sn"
                if age>900 or age<0:
                    freshness+=' | DIKKAT: GUNCELLIGI DOGRULANMADI'
                payload=stored_json_loads(scan['payload'])
            lines=[header,freshness]
            if command in {'/ajantoplanti','/arastirma'}:
                from .agent_research import report
                from .model_team import report as model_report
                lines.extend(model_report(db))
                lines.extend(report(db,limit=8))
            elif command=='/saglik':
                from .scan_health import report
                lines.extend(report(payload,now))
            elif command=='/profiller':
                from .instrument_journal import profiles_report
                lines.extend(profiles_report())
            elif command=='/haberler':
                from .instrument_news import report
                from .specialty_feeds import health_report
                lines.extend(health_report(db))
                lines.extend(report(db))
            elif command=='/ajannotlari':
                from .instrument_journal import notes_report
                lines.extend(notes_report(db))
            elif command=='/durum':
                states=db.execute('SELECT status,count(*) n FROM v3_paper_trades GROUP BY status').fetchall()
                results=[r[0] for r in db.execute("SELECT net_r FROM v3_paper_trades WHERE status='CLOSED'")]
                lines.extend(f"{r['status']}: {r['n']}" for r in states)
                lines.append(f"Kapanan: {len(results)} | Toplam: {sum(results):.2f}R")
                from .paper_statistics import report
                lines.extend(report(db,compact=True))
                lines.append('Gercek broker bakiyesi/pozisyonu degildir.')
            elif command=='/basari':
                from .paper_statistics import report
                lines.extend(report(db))
            elif command=='/stratejiler':
                from .paper_statistics import strategy_report
                lines.extend(strategy_report(db))
            elif command=='/nedenyok':
                from .family_diagnostics import report
                lines.extend(report(db,now))
            elif command=='/maliyetler':
                from .paper_costs import costs_report
                lines.extend(costs_report(db))
            elif command=='/cikislar':
                from .exit_trials import report_lines
                lines.extend(report_lines(db))
            elif command=='/pozisyonlar':
                from .model_team import report as model_report
                lines.extend(model_report(db))
                rows=db.execute("SELECT id,symbol,side,entry,stop,tp1,tp2,opened_at FROM v3_paper_trades WHERE status IN ('OPEN','TRACKING') ORDER BY id DESC LIMIT 10").fetchall()
                has_coach = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v3_position_coach'").fetchone()
                def coach_note(trade_id):
                    note = db.execute("SELECT note,at FROM v3_position_coach WHERE trade_id=?", (trade_id,)).fetchone() if has_coach else None
                    return [f"Kural tabanli gozlem | {note[0]} | UTC {note[1]}"] if note else []
                for r in rows:
                    lines.append(f"#{r['id']} {r['symbol']} {r['side']}\nGiris {r['entry']} | SL {r['stop']} | TP1 {r['tp1']} | TP2 {r['tp2']}\nAcilis UTC: {r['opened_at']}")
                    lines.extend(coach_note(r['id']))
                if not rows: lines.append('Acik demo pozisyon yok.')
                lines.append('SON KAPANAN / BELIRSIZ DEMO SONUCLAR')
                closed=db.execute("SELECT id,symbol,side,status,net_r,closed_at FROM v3_paper_trades WHERE status IN ('CLOSED','AMBIGUOUS') ORDER BY id DESC LIMIT 5").fetchall()
                for row in closed:
                    event=db.execute("SELECT detail FROM v3_paper_events WHERE trade_id=? AND event='CLOSED' ORDER BY id DESC LIMIT 1",(row['id'],)).fetchone()
                    lines.append(f"#{row['id']} {row['symbol']} {row['side']} | {row['status']} | {row['net_r']}R | UTC {row['closed_at']} | {str(event[0])[:100] if event else 'Cikis ayrintisi yok'}")
                    lines.extend(coach_note(row['id']))
            elif command=='/piyasalar':
                rows=db.execute('SELECT at,payload FROM v3_market_group_scans WHERE at>=? ORDER BY id DESC LIMIT 288',
                    ((now-timedelta(hours=24)).isoformat(),)).fetchall()
                lines.extend(market_diagnostics(rows,payload))
            elif command=='/veri':
                for group,stats in payload.get('groups',{}).items():
                    lines.append(f"{group}: {stats.get('analysed',0)}/{stats.get('scanned',0)} analiz | veri uyarisi {stats.get('data_issues',0)}")
                issues=[(s,r) for s,r in payload.get('assets',{}).items() if any(not v.get('fresh',False) for v in r.get('health',{}).values()) or not r.get('health')]
                for symbol,row in issues[:15]:
                    h=row.get('health',{}).get('5m',{})
                    lines.append(f"{symbol}: M5 yas={h.get('close_age_seconds','bilinmiyor')} sn | "+','.join(row.get('blockers',()))[:120])
                lines.append('Piyasa kapaliysa eski son mum tek basina ariza kaniti degildir.')
            elif command=='/adaylar':
                from .evidence_reports import candidate_report
                # Include the latest record even when stale; the header warns
                # about age. Older directional observations are labelled history.
                rows=db.execute('SELECT at,payload FROM v3_market_group_scans WHERE id=(SELECT MAX(id) FROM v3_market_group_scans) OR (at>=? AND at<=?) ORDER BY id DESC LIMIT 865',
                    ((now-timedelta(hours=72)).isoformat(),now.isoformat())).fetchall()
                lines.extend(candidate_report(rows))
            elif command=='/hareketler':
                from .evidence_reports import movement_report
                lines.extend(movement_report(db))
            elif command=='/kayiplar':
                from .evidence_reports import loss_report
                lines.extend(loss_report(db))
            elif command=='/saglayicilar':
                from .analysis_split import report_lines
                lines.extend(report_lines(path))
            elif command=='/girisdeneyleri':
                from .entry_lab import report_lines
                lines.extend(report_lines(path,now=now))
            elif command=='/deneyler':
                from .agents.lab import AgentLab
                from .evidence_reports import experiment_report
                from .entry_lab import report_lines
                lines.extend(report_lines(path,now=now))
                lines.extend(experiment_report(AgentLab(path).report()))
            else:
                from .evidence_reports import team_report, blocker_summary
                rows=db.execute('SELECT at,symbol,decision,blockers FROM v3_paper_reviews ORDER BY id DESC LIMIT 8').fetchall()
                lines.extend(f"{r['at']} | {r['symbol']} {r['decision']} | {blocker_summary(r['blockers'])}" for r in rows)
                session=db.execute('SELECT at,symbol,review_json FROM v3_agent_team_sessions ORDER BY id DESC LIMIT 1').fetchone()
                lines.extend(team_report(session))
                lines.append('Kurallara dayali ajanlar; otomatik kod/strateji degisikligi yok.')
            text='\n'.join(lines)
            return text if len(text)<=14000 else text[:13900]+'\nRapor uzunluk sinirinda kesildi; tum kayitlari kapsamiyor.'
    except (sqlite3.Error,ValueError,TypeError,KeyError):
        return header+'Durum kaydi henuz hazir degil veya okunamiyor. Bu, sifir pozisyon oldugu anlamina gelmez.'


def market_diagnostics(rows, latest):
    """Bounded observed evidence; no invented explanation or signal quotas."""
    from collections import Counter
    from .market_groups import group_for, LABELS
    from .assets import list_asset_profiles
    profiles=[p for p in list_asset_profiles() if group_for(p.symbol) in {'metals','energy','indices'}]
    counters={p.symbol:dict(scans=0,directional=0,opened=0,m5_bad=0,blockers=Counter()) for p in profiles}
    for scan in rows:
        payload=stored_json_loads(scan['payload'])
        for symbol,record in payload.get('assets',{}).items():
            if symbol not in counters: continue
            item=counters[symbol]
            item['scans']+=1
            item['directional']+=int(record.get('decision') in {'BUY','SELL'})
            item['opened']+=int(record.get('stage')=='paper_opened')
            h=record.get('health',{}).get('5m',{})
            item['m5_bad']+=int(not h.get('available') or not h.get('fresh'))
            item['blockers'].update(record.get('blockers',()))
    lines=[f"PIYASA TESHISI | son 24 saat icinden {len(rows)} kayit (en fazla 288)"]
    if rows:
        lines.append(f"Gozlenen donem UTC: {rows[-1]['at']} -> {rows[0]['at']}")
    else:
        lines.append('Donem kaniti yok; sinyal yok sonucu cikarilamaz.')
    for group in ('metals','energy','indices'):
        lines.append(LABELS[group])
        for profile in profiles:
            if group_for(profile.symbol)!=group: continue
            item=counters[profile.symbol]
            record=latest.get('assets',{}).get(profile.symbol,{})
            h=record.get('health',{}).get('5m',{})
            blockers=', '.join(f"{name}:{count}" for name,count in item['blockers'].most_common(2))
            lines.append(f"{profile.symbol}: tarama={item['scans']} yon={item['directional']} acilan={item['opened']} M5_uyari={item['m5_bad']}")
            lines.append(f"Son M5={str(h.get('candle_at','yok'))[:32]} kaynak={str(h.get('provider','bilinmiyor'))[:35]} | yenileme={record.get('repair',{}).get('status','bilinmiyor')}")
            lines.append('Engeller: '+(blockers or 'Kayit yok'))
    lines.append('Uyarilar seans kapanisini da kapsayabilir; acilan sayisi tarama anini gosterir, guncel acik pozisyon sayisi degildir.')
    return lines

class StatusCommandService:
    def __init__(self,path,*,fetch=None,send=None,clock=time.time):
        self.path=Path(path)
        self.clock=clock
        self.fetch=fetch or self._fetch
        if send is None:
            from telegram_engine import send_telegram
            send=send_telegram
        self.send=send
        self.stop_event=threading.Event()
        self.thread=None
        self.offset=0

    def _fetch(self,offset):
        token=os.environ['TG_BOT_TOKEN'].strip()
        request=Request('https://api.telegram.org/bot'+token+'/getUpdates',
            data=urlencode(dict(offset=offset,limit=20,timeout=0,
                                allowed_updates=json.dumps(['message']))).encode(),
            method='POST')
        with urlopen(request,timeout=8) as response:
            payload=json.loads(response.read())
        if payload.get('ok') is not True:
            raise ValueError('TELEGRAM_UPDATES_NOT_CONFIRMED')
        return payload['result']

    def poll_once(self):
        updates=self.fetch(self.offset)
        sent=0
        for update in updates:
            update_id=update.get('update_id')
            if type(update_id) is not int or update_id<self.offset:
                continue
            # At-most-once replies; never replay a command after send failure.
            self.offset=update_id+1
            command=authorized_command(update,os.getenv('TG_CHAT_ID',''),self.clock())
            if command and sent<3:
                self.send(status_text(self.path,command))
                sent+=1
        return sent

    def _run(self):
        while not self.stop_event.is_set():
            try:
                # Discard pre-start backlog; do not answer historical commands.
                updates=self.fetch(-1)
                self.offset=max((u['update_id']+1 for u in updates),default=0)
                break
            except Exception:
                LOG.warning('TELEGRAM_STATUS_COMMANDS | reason=INITIAL_SYNC_FAILED | retry_seconds=60')
                if self.stop_event.wait(60):
                    return
        while not self.stop_event.is_set():
            wait=5
            try:
                self.poll_once()
            except Exception:
                # Never log exception strings: urllib exceptions contain token URLs.
                LOG.warning('TELEGRAM_STATUS_COMMANDS | reason=POLL_FAILED | retry_seconds=60')
                wait=60
            self.stop_event.wait(wait)

    def start(self):
        if (os.getenv('V2_TELEGRAM_ENABLED','false').lower()!='true'
                or os.getenv('TG_STATUS_COMMANDS_ENABLED','true').lower()!='true'
                or not os.getenv('TG_BOT_TOKEN','').strip()
                or not os.getenv('TG_CHAT_ID','').strip()):
            return False
        if self.thread and self.thread.is_alive():
            return True
        self.thread=threading.Thread(target=self._run,name='telegram-status',daemon=True)
        self.thread.start()
        LOG.info('TELEGRAM_STATUS_COMMANDS | mode=READ_ONLY | enabled=true')
        return True

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=9)

