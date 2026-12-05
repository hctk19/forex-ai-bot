"""Matched exit policies on the identical admitted PAPER entry. No orders or promotion."""
from datetime import datetime,timedelta
import json
from math import isfinite
from .paper_statistics import summarize

POLICIES=('baseline','partial_1r','breakeven_1r')

LOCK_POLICY = 'lock_half_r_after_1_5r'


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_exit_trials (
        trade_id INTEGER, policy TEXT, symbol TEXT, side TEXT, opened_at TEXT,
        entry REAL, initial_stop REAL, stop REAL, tp1 REAL, tp2 REAL,
        friction REAL, risk REAL, half_spread REAL DEFAULT 0,
        partial INTEGER DEFAULT 0, realized_r REAL DEFAULT 0,
        protected INTEGER DEFAULT 0, status TEXT DEFAULT 'OPEN',
        net_r REAL,last_bar TEXT,closed_at TEXT,exit_reason TEXT,
        PRIMARY KEY(trade_id,policy))""")

    if 'entry_atr' not in {r[1] for r in db.execute('PRAGMA table_info(v3_exit_trials)')}:
        db.execute('ALTER TABLE v3_exit_trials ADD COLUMN entry_atr REAL')


def admit(db,trade_id,candidate,review,now):
    if not candidate.strategy_id.startswith(('family_v2_','instrument_v1_')):
        return
    entry=next(f['metrics']['entry_reference'] for f in review['findings'] if f['agent']=='risk_manager')
    friction=candidate.estimated_slippage+candidate.extra_cost_price_units
    risk=abs(entry-candidate.stop)+friction
    if not isfinite(risk) or risk<=0:
        return
    quote=review.get('entry_audit',{}).get('cost_evidence',{})
    half=quote.get('spread',0)/2 if quote.get('applied') else 0
    side=1 if candidate.side=='BUY' else -1
    for policy in (*POLICIES, LOCK_POLICY, 'atr_trail'):
        if policy=='atr_trail' and not (candidate.atr and isfinite(candidate.atr) and candidate.atr>0):
            continue
        tp1,tp2=candidate.target,candidate.target2
        if policy=='partial_1r':
            # 1R after disclosed friction; never move an existing nearer target outward.
            tp1=min(candidate.target,entry+side*(risk+friction)) if side==1 else max(candidate.target,entry+side*(risk+friction))
            tp2=candidate.target2 if candidate.target2 is not None else candidate.target
            if side*(tp2-tp1)<=0: tp2=None
        db.execute("""INSERT OR IGNORE INTO v3_exit_trials
            (trade_id,policy,symbol,side,opened_at,entry,initial_stop,stop,tp1,tp2,friction,risk,half_spread,entry_atr)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (trade_id,policy,candidate.symbol,candidate.side,now.isoformat(),entry,candidate.stop,
             candidate.stop,tp1,tp2,friction,risk,half,candidate.atr))

def observe(db,symbol,candles,now,bar_seconds):
    db.row_factory=__import__('sqlite3').Row
    rows=db.execute("SELECT * FROM v3_exit_trials WHERE symbol=? AND status='OPEN'",(symbol,)).fetchall()
    stamps=[b.timestamp for b in candles]
    if stamps!=sorted(set(stamps)):
        return
    for saved in rows:
        row=dict(saved)
        side=1 if row['side']=='BUY' else -1
        opened=datetime.fromisoformat(row['opened_at'])
        for bar in candles:
            if (bar.timestamp<opened or bar.timestamp+timedelta(seconds=bar_seconds)>now
                    or row['last_bar'] and bar.timestamp<=datetime.fromisoformat(row['last_bar'])):
                continue
            # Candle sources are mid OHLC; observed entry half-spread is an explicit
            # constant EXIT spread assumption, never a measured future spread.
            offset=-side*row['half_spread']
            low,high,opening=bar.low+offset,bar.high+offset,bar.open+offset
            stop=row['stop']
            target=row['tp2'] if row['partial'] else row['tp1']
            stop_hit=low<=stop if side==1 else high>=stop
            target_hit=high>=target if side==1 else low<=target
            trigger_r = 1.5 if row['policy']==LOCK_POLICY else 1.0
            trigger=row['entry']+side*(trigger_r*row['risk']+row['friction'])
            protect_hit=(high>=trigger if side==1 else low<=trigger) and row['policy'] in ('breakeven_1r', LOCK_POLICY) and not row['protected']
            status='OPEN';reason=None;net=None
            if stop_hit and (target_hit or protect_hit):
                status='AMBIGUOUS';reason='SAME_BAR_STOP_AND_TARGET_OR_PROTECTION'
            elif stop_hit:
                fill=min(stop,opening) if side==1 else max(stop,opening)
                remaining=.5 if row['partial'] else 1.
                net=row['realized_r']+remaining*(side*(fill-row['entry'])-row['friction'])/row['risk']
                status='CLOSED';reason='SL_AFTER_PARTIAL' if row['partial'] else 'PROTECTED_STOP' if row['protected'] else 'SL'
            elif target_hit:
                if not row['partial'] and row['tp2'] is not None:
                    second=high>=row['tp2'] if side==1 else low<=row['tp2']
                    if second:
                        status='AMBIGUOUS';reason='SAME_BAR_TP1_TP2'
                    else:
                        row['partial']=1
                        row['realized_r']=.5*(side*(row['tp1']-row['entry'])-row['friction'])/row['risk']
                        row['stop']=row['entry']+side*row['friction'] if row['policy']=='partial_1r' or row['protected'] else row['entry']
                else:
                    net=row['realized_r']+(.5 if row['partial'] else 1.)*(side*(target-row['entry'])-row['friction'])/row['risk']
                    status='CLOSED';reason='TP2' if row['partial'] else 'TP1'
            elif protect_hit:
                row['protected']=1
                level=row['entry']+side*(row['friction']+(.5*row['risk'] if row['policy']==LOCK_POLICY else 0))
                row['stop']=max(stop,level) if side==1 else min(stop,level)
            if status=='OPEN' and row['policy']=='atr_trail':
                close=bar.close+offset
                # Advance only on a completed bar, effective on subsequent bars.
                if side*(close-row['entry']) >= row['risk']+row['friction']:
                    level=close-side*1.5*row['entry_atr']
                    row['stop']=max(row['stop'],level) if side==1 else min(row['stop'],level)
            row['last_bar']=bar.timestamp.isoformat()
            closed=(bar.timestamp+timedelta(seconds=bar_seconds)).isoformat() if status!='OPEN' else None
            db.execute("""UPDATE v3_exit_trials SET stop=?,partial=?,realized_r=?,protected=?,
                status=?,net_r=?,last_bar=?,closed_at=?,exit_reason=? WHERE trade_id=? AND policy=?""",
                (row['stop'],row['partial'],row['realized_r'],row['protected'],status,net,
                 row['last_bar'],closed,reason,row['trade_id'],row['policy']))
            if status!='OPEN':
                break

def report(db):
    try:
        rows=db.execute('SELECT trade_id,policy,status,net_r FROM v3_exit_trials ORDER BY trade_id').fetchall()
    except __import__('sqlite3').Error:
        rows=[]
    trades={}
    for tid,policy,status,value in rows:
        trades.setdefault(tid,{})[policy]=(status,value)
    matched={tid:arms for tid,arms in trades.items() if all(
        p in arms and arms[p][0]=='CLOSED' and type(arms[p][1]) in (int,float)
        and isfinite(arms[p][1]) for p in POLICIES)}
    arms={}
    for p in POLICIES:
        values=[arms_[p][1] for arms_ in matched.values()]
        stats=summarize(values)
        stats.pop('max_drawdown_r',None)
        allrows=[r for r in rows if r[1]==p]
        arms[p]=dict(stats,open=sum(r[2]=='OPEN' for r in allrows),
                     ambiguous=sum(r[2]=='AMBIGUOUS' for r in allrows),
                     total_registered=len(allrows))
        if p!='baseline':
            deltas=[arms_[p][1]-arms_['baseline'][1] for arms_ in matched.values()]
            arms[p]['paired_mean_delta_r']=sum(deltas)/len(deltas) if deltas else None
    pairs=[(a[LOCK_POLICY][1],a['baseline'][1]) for a in trades.values()
           if all(p in a and a[p][0]=='CLOSED' and a[p][1] is not None for p in (LOCK_POLICY,'baseline'))]
    lock_result=dict(policy=LOCK_POLICY,matched=len(pairs),
        mean_delta_r=sum(x-y for x,y in pairs)/len(pairs) if pairs else None)
    atr_pairs=[(a['atr_trail'][1],a['baseline'][1]) for a in trades.values()
               if all(p in a and a[p][0]=='CLOSED' and a[p][1] is not None for p in ('atr_trail','baseline'))]
    atr_comparison={p:summarize([pair[i] for pair in atr_pairs]) for i,p in enumerate(('atr_trail','baseline'))}
    return dict(atr_comparison=atr_comparison,profit_lock=lock_result,mode='MATCHED_EXIT_TRIALS_V1',matched_closed=len(matched),registered=len(trades),
                unmatched=len(trades)-len(matched),arms=arms,automatic_promotion=False,
                minimum_validation_sample=40,profitability_verified=False,
                limitation='Same entry cohort only; unknown intrabar order and unmatched outcomes are excluded. Exit spread/slippage remain assumptions.')

def report_lines(db):
    r=report(db)
    lines=[f"AYNI GIRIS / FARKLI CIKIS | kayit={r['registered']} eslesmis_kapanis={r['matched_closed']} tamamlanmamis_veya_belirsiz={r['unmatched']}"]
    lines.append('1.5R sonrasi 0.5R koruma / baz ile eslesmis sonuc: '+str(r['profit_lock']))
    lines.append('ATR takip / ayni girisler: '+str(r['atr_comparison']))
    for p,s in r['arms'].items():
        lines.append(f"{p}: kar={s['wins']} zarar={s['losses']} basa_bas={s['breakeven']} R={s['total_r']:.3f} | acik={s['open']} belirsiz={s['ambiguous']} | eslesmis_delta_R={s.get('paired_mean_delta_r')}")
    lines.append('baseline=mevcut cikis; partial_1r=1R seviyesinde yari kapat+sonraki mumlarda maliyet basa basi; breakeven_1r=1R sonrasi stopu maliyet basa basina tasi.')
    lines.append('Yalniz ayni islem IDleri tum kollarda kesin kapandiginda karsilastirilir. Eski islemlere deney sonucu uydurulmaz.')
    lines.append('En az 40 eslesmis kapanis ilk inceleme esigidir; istatistiksel yeterlilik garantisi degildir. Otomatik terfi YOK.')
    return lines
