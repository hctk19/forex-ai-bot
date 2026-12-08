"""Forward-only evidence for the V4 paper review. No execution or promotion."""
from collections import Counter
from contextlib import closing
from datetime import datetime
from math import isfinite
import sqlite3

from .market_groups import group_for
from .paper_statistics import summarize

WINDOW_SIZE = 20


def initialize(db, now):
    db.execute("""CREATE TABLE IF NOT EXISTS v4_epoch (
        id INTEGER PRIMARY KEY CHECK(id=1), started_at TEXT NOT NULL)""")
    db.execute("INSERT OR IGNORE INTO v4_epoch VALUES(1,?)", (now.isoformat(),))
    db.execute("""CREATE TABLE IF NOT EXISTS v4_entry_pairs (
        policy TEXT NOT NULL, trade_id INTEGER NOT NULL, symbol TEXT NOT NULL,
        at TEXT NOT NULL, PRIMARY KEY(policy,trade_id))""")
    db.execute("CREATE INDEX IF NOT EXISTS v4_entry_pair_order ON v4_entry_pairs(policy,at,trade_id)")


def record_additional(db, symbol, candle, now):
    # Preserve the contemporaneous baseline decision before the short-lived
    # scan ledger is pruned. Existing pre-epoch rows cannot enter this study.
    db.execute("""INSERT OR IGNORE INTO v4_entry_pairs
        SELECT e.policy,e.trade_id,e.symbol,e.at FROM entry_observations e
        JOIN entry_observations b ON b.policy='baseline' AND b.symbol=e.symbol AND b.candle_at=e.candle_at
        WHERE e.symbol=? AND e.candle_at=? AND e.policy!='baseline' AND e.opened=1
              AND e.trade_id IS NOT NULL AND b.decision!='ERROR'
              AND (b.opened=0 OR e.side!=b.side)
              AND e.at>=(SELECT started_at FROM v4_epoch WHERE id=1)
              AND b.at>=(SELECT started_at FROM v4_epoch WHERE id=1)
              AND e.at<=? AND b.at<=?""",(symbol,candle,now.isoformat(),now.isoformat()))


def _finite(value):
    return isinstance(value,(float,int)) and isfinite(value)


def _before(timestamp, now):
    return timestamp is not None and datetime.fromisoformat(timestamp) <= now


def windows(rows, *, size=WINDOW_SIZE, paired=False):
    """Chronological cohorts. Pending earlier entries cannot be skipped."""
    def collect(after, start_index):
        accepted=[]
        for index in range(start_index,len(rows)):
            opened,closed,value,baseline,status=rows[index]
            if after and opened<=after:
                continue
            if status=='PENDING':
                return accepted,index
            if status=='CLOSED':
                accepted.append((closed,value,baseline))
                if len(accepted)==size:
                    return accepted,index+1
        return accepted,len(rows)

    first,index=collect(None,0)
    cutoff=max(row[0] for row in first) if len(first)==size else None
    second=collect(cutoff,index)[0] if cutoff else []

    def metrics(found):
        stats=summarize([row[1] for row in found])
        if paired and found:
            base=summarize([row[2] for row in found])
            stats['baseline_total_r']=base['total_r']
            stats['mean_delta_r']=stats['mean_r']-base['mean_r']
        return stats

    a,b=metrics(first),metrics(second)
    positive = all(x['mean_r'] is not None and x['mean_r']>0
                   and (not paired or x['mean_delta_r']>0) for x in (a,b))
    ready=len(first)==len(second)==size
    return dict(first=a,forward=b,excluded_ambiguous=sum(row[4]=='EXCLUDED' for row in rows),
                pending=sum(row[4]=='PENDING' for row in rows),forward_after=cutoff,
                status=('REVIEW_ELIGIBLE' if positive else 'NOT_VALIDATED') if ready else 'COLLECTING')


def _entry_rows(ledger, path, policy, now):
    if not path.exists():
        return []
    evidence=ledger.execute("""SELECT trade_id,symbol,at FROM v4_entry_pairs WHERE policy=? AND at<=?
                                ORDER BY at,trade_id""",(policy,now.isoformat())).fetchall()
    if not evidence:
        return []
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as lane:
        trades={row[0]:row[1:] for row in lane.execute(
            "SELECT id,status,net_r,closed_at FROM v3_paper_trades WHERE opened_at>=?",
            (evidence[0][2],))}
    parsed=[]
    for tid,symbol,at in evidence:
        state,value,closed=trades.get(tid,('OPEN',None,None))
        status='PENDING'
        if _before(closed,now):
            status='CLOSED' if state=='CLOSED' and _finite(value) else 'EXCLUDED'
        parsed.append((symbol,(at,closed,value,None,status)))
    return parsed


def report(db, path, now):
    from .entry_lab import ledger_path, lane_path
    from .entry_policies import POLICIES, STRUCTURE_POLICY
    from .exit_trials import LOCK_POLICY, STALL_POLICY, loss_paths
    from .family_diagnostics import summary
    main=db.execute("""SELECT status,COUNT(*) FROM v3_paper_trades
                       WHERE opened_at<=? GROUP BY status""",(now.isoformat(),)).fetchall()
    funnel=summary(db,now)
    rollup=Counter()
    for group in funnel.get('groups',{}).values():
        rollup.update(group['blockers'])
    result=dict(version='V4_PAPER_VALIDATION_1', automatic_promotion=False,
        minimum_per_window=WINDOW_SIZE,today_24h={k:funnel[k] for k in
            ('evaluations','paper_opened','paper_active','paper_telegram_sent')},
        blockers=dict(rollup.most_common(6)),lifetime_states=dict(main),
        loss_paths=loss_paths(db),entry={},exit={})
    ledger=ledger_path(path)
    if not ledger.exists():
        return result
    with closing(sqlite3.connect(ledger.resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as edb:
        if not edb.execute("SELECT 1 FROM sqlite_master WHERE name='v4_epoch'").fetchone():
            return result
        epoch=edb.execute("SELECT started_at FROM v4_epoch WHERE id=1").fetchone()
        if not epoch:
            return result
        result['started_at']=epoch[0]
        for policy in POLICIES:
            if policy=='baseline':
                continue
            extras=_entry_rows(edb,lane_path(path,policy),policy,now)
            outcomes=windows([row for _,row in extras])
            outcomes['added']=len(extras)
            outcomes['mean_r']=summarize([row[2] for _,row in extras if row[4]=='CLOSED'])['mean_r']
            counts=Counter(group_for(symbol) for symbol,_ in extras)
            outcomes['groups']=dict(counts)
            if policy==STRUCTURE_POLICY:
                outcomes['status']='BY_FAMILY'
                outcomes['by_family']={}
                for group in ('forex','metals','energy','indices'):
                    family=[row for symbol,row in extras if group_for(symbol)==group]
                    measured=windows(family)
                    outcomes['by_family'][group]=dict(
                        added=len(family),status=measured['status'],
                        closed=[measured[k]['closed'] for k in ('first','forward')],
                        total_r=[measured[k]['total_r'] for k in ('first','forward')])
            result['entry'][policy]=outcomes
    result['main_since_start']=summarize([r[0] for r in db.execute("""SELECT net_r FROM v3_paper_trades
        WHERE opened_at>=? AND status='CLOSED' AND closed_at<=? ORDER BY closed_at,id""",
        (epoch[0],now.isoformat()))])
    for policy in ('partial_1r','breakeven_1r',LOCK_POLICY,'atr_trail',STALL_POLICY):
        pairs=[]
        for opened,a_state,a_r,a_at,b_state,b_r,b_at in db.execute("""SELECT
                a.opened_at,a.status,a.net_r,a.closed_at,b.status,b.net_r,b.closed_at
                FROM v3_exit_trials a JOIN v3_exit_trials b ON a.trade_id=b.trade_id AND b.policy='baseline'
                WHERE a.policy=? AND a.opened_at>=? AND a.opened_at<=? ORDER BY a.opened_at,a.trade_id""",
                (policy,epoch[0],now.isoformat())):
            status='PENDING'
            if _before(a_at,now) and _before(b_at,now):
                status=('CLOSED' if a_state==b_state=='CLOSED' and _finite(a_r) and _finite(b_r) else 'EXCLUDED')
            pairs.append((opened,max(a_at or '',b_at or ''),a_r,b_r,status))
        result['exit'][policy]=windows(pairs,paired=True)
    return result


def report_lines(result):
    f=result['today_24h']
    lines=['V4 | PAPER DOĞRULAMA',
           f"Son 24 saat: {f['evaluations']} değerlendirme | {f['paper_opened']} işlem | {f['paper_telegram_sent']} bildirim",
           'Değerlendirmeler tekrar taramaları içerir.']
    if result['blockers']:
        lines.append('Öne çıkan engeller: '+', '.join(f'{k}={n}' for k,n in result['blockers'].items()))
    if 'started_at' not in result:
        return lines+['İlk V4 deney taraması bekleniyor.']
    main=result['main_since_start']
    lines.append(f"Başlangıç UTC {result['started_at']} | ana PAPER {main['closed']} kapanış / {main['total_r']:.2f}R")
    if result['loss_paths']:
        lines.append('Tüm geçmişte zarar türleri: '+', '.join(f"{k}={v['count']}" for k,v in result['loss_paths'].items()))
    lines.append(f"İlk dönem ve sonraki bağımsız dönem: {WINDOW_SIZE} kesin kapanış/dönem. Otomatik terfi yok.")
    for title,section in [('EK GİRİŞLER','entry'),('AYNI GİRİŞTE ÇIKIŞLAR','exit')]:
        lines.append(title)
        for name,s in result[section].items():
            if 'by_family' in s:
                for family,m in s['by_family'].items():
                    lines.append(f"{family} yapı deneyi: {m['status']} | ek {m['added']} | "
                                 f"kapanış {m['closed'][0]}/{m['closed'][1]} | R {m['total_r']}")
                continue
            a,b=s['first'],s['forward']
            label={'COLLECTING':'örnek bekliyor','REVIEW_ELIGIBLE':'incelemeye hazır',
                   'NOT_VALIDATED':'tekrar doğrulanmadı'}[s['status']]
            delta=f" | işlem başına fark {a.get('mean_delta_r')}/{b.get('mean_delta_r')}R" if section=='exit' else ''
            lines.append(f"{name}: {label} | {a['closed']}/{b['closed']} | "
                         f"R {a['total_r']:.2f}/{b['total_r']:.2f} | açık {s['pending']} | belirsiz veya geçersiz {s['excluded_ambiguous']}"+delta)
    return lines
