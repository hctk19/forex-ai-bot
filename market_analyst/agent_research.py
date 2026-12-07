"""Evidence-based research meetings for every instrument, including early WAITs.

Research reports are distinct from trade approval and never grant execution authority.
"""
from collections import Counter
from datetime import timedelta
import json
import logging
import sqlite3
from math import isfinite

LOG = logging.getLogger(__name__)
ROLES = ('market_scanner','strategy','macro_news','execution','risk_manager',
         'trade_manager','performance','supervisor')

def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS v3_research_meetings(
        symbol TEXT,strategy_id TEXT,at TEXT,payload TEXT,
        PRIMARY KEY(symbol,strategy_id))''')
    db.execute('''CREATE TABLE IF NOT EXISTS v3_research_observations(
        symbol TEXT,strategy_id TEXT,bar_at TEXT,at TEXT,blocker TEXT,
        PRIMARY KEY(symbol,strategy_id,bar_at))''')
    db.execute('CREATE INDEX IF NOT EXISTS v3_research_observation_time ON v3_research_observations(at)')

def _assignment(blocker, failed):
    if any(t in blocker for t in ('STALE','DATA_GAP','DATA_UNAVAILABLE','TIMESTAMP','HISTORY','CLOCK')):
        return 'market_scanner','VERIFY_PROVIDER_AND_CLOSED_CANDLE_CONTINUITY','CURRENT_CONTIGUOUS_BROKER_BARS'
    if 'CLOSED' in blocker:
        return 'market_scanner','VERIFY_BROKER_REOPEN_AND_CURRENT_M5','BROKER_OPEN_AND_CURRENT_CLOSED_M5'
    if 'SESSION' in blocker or 'WEEKEND' in blocker:
        return 'market_scanner','WAIT_FOR_PROFILE_SESSION','PROFILE_SESSION_ACTIVE'
    if 'NEWS' in blocker or 'EVENT' in blocker:
        return 'macro_news','VERIFY_INSTRUMENT_FEEDS_AND_CALENDAR','CURRENT_VERIFIED_NEWS_AND_CALENDAR'
    if 'SPREAD' in blocker or 'QUOTE' in blocker:
        return 'execution','RECHECK_OBSERVED_SPREAD_AND_QUOTE','FRESH_QUOTE_WITHIN_EXISTING_SPREAD_LIMIT'
    if 'RR' in blocker or 'net_rr' in failed:
        return 'strategy','WAIT_FOR_ENTRY_OR_STRUCTURE_TO_IMPROVE_NET_RR','EXISTING_RR_WITH_NEAREST_REAL_TARGET'
    if 'RISK' in blocker or 'CAPITAL' in blocker or 'EXPOSURE' in blocker:
        return 'risk_manager','RECHECK_EXISTING_PORTFOLIO_LIMITS','CURRENT_CAPITAL_AND_EXPOSURE_LIMITS_PASS'
    return 'strategy','REPLAY_FAILED_SETUP_AND_COLLECT_FORWARD_EVIDENCE','ALL_MODEL_CHECKS_AND_FULL_AGENT_REVIEW'

def record(db, review, now):
    strategy=str(review.get('strategy_id',''))
    if not strategy.startswith('instrument_v1_'): return
    initialize(db)
    evidence=review.get('strategy_evidence') or {}
    if evidence.get("watch_bar") and not evidence.get("entry_experiment"):
        from .candidate_watch import observe
        observe(db, review, evidence, now)
    blockers=list(review.get('blockers') or [])
    checks=evidence.get('checks') or {}
    failed=[k for k,v in checks.items() if v is False]
    primary=blockers[0] if blockers else 'PAPER_ADMITTED' if review.get('paper_opened') else 'NO_ADMISSION_RECORDED'
    bar=evidence.get('reference_candle_at')
    if bar:
        db.execute('INSERT OR IGNORE INTO v3_research_observations VALUES(?,?,?,?,?)',
            (review['symbol'],strategy,bar,now.isoformat(),primary))
    since=(now-timedelta(days=5)).isoformat()
    db.execute('DELETE FROM v3_research_observations WHERE at<?',(since,))
    db.execute('DELETE FROM v3_research_meetings WHERE at<?',(since,))
    unique=db.execute('SELECT COUNT(*) FROM v3_research_observations WHERE symbol=? AND strategy_id=?',
        (review['symbol'],strategy)).fetchone()[0]
    # Closed outcomes are real stored PAPER results, never repeated scans.
    outcomes=[]
    try:
        for result,raw in db.execute("SELECT net_r,review_json FROM v3_paper_trades WHERE symbol=? AND status='CLOSED'",
                                     (review['symbol'],)):
            try:matched=json.loads(raw).get('strategy_id')==strategy
            except (TypeError,ValueError):matched=False
            if matched and type(result) in (int,float) and isfinite(result):outcomes.append(result)
    except sqlite3.OperationalError: pass
    findings={f['agent']:f for f in review.get('findings',())}
    quote={};portfolio={}
    try:
        q=db.execute('SELECT payload FROM v3_quote_evidence WHERE symbol=? ORDER BY id DESC LIMIT 1',
                     (review['symbol'],)).fetchone()
        if q:quote=json.loads(q[0])
    except (sqlite3.OperationalError,ValueError,TypeError):pass
    try:
        portfolio=dict(db.execute('SELECT status,COUNT(*) FROM v3_paper_trades GROUP BY status').fetchall())
    except sqlite3.OperationalError:pass
    owner,action,acceptance=_assignment(primary,failed)
    reports=[]
    for role in ROLES:
        actual=findings.get(role)
        status=('PASS' if actual['passed'] else 'VETO') if actual else 'DEFERRED'
        reason=actual.get('reason') if actual else 'TRADE_REVIEW_NOT_REACHED'
        data={}
        if role=='market_scanner':
            data=dict(reference_candle_at=bar,data_blockers=[b for b in blockers if any(t in b for t in ('DATA','STALE','HISTORY','TIMESTAMP'))])
            if bar and not actual: status='EVIDENCE_PRESENT';reason='PLANNER_CLOSED_CANDLE_EVIDENCE'
        elif role=='strategy':
            data=dict(closest_model=evidence.get('closest_model'),failed_checks=failed,
                      attempts=evidence.get('attempts',[]),rules_revision=evidence.get('rules_revision'))
            if not actual: status='WAIT';reason=primary
        elif role=='macro_news':
            data=dict(calendar=review.get('calendar_evidence') or {},
                      instrument_news=review.get('research_news_evidence') or {})
            if not actual and (data['calendar'] or data['instrument_news']):
                status='RESEARCH_CHECKED';reason='NEWS_CLEARANCE_OBSERVED_NO_ENTRY_AUTHORITY'
        elif role=='execution':
            data=review.get('cost_evidence') or review.get('entry_audit',{}).get('cost_evidence',{})
            if not actual and quote:
                status='PARTIAL';reason='OBSERVED_QUOTE_REQUIRES_CONFIRMED_STOP'
                data=dict(quote=quote,spread_to_stop_checked=False)
        elif role=='risk_manager':
            data=dict(portfolio_states=portfolio,entry_risk_checked=bool(actual),live_allowed=False)
            if not actual and portfolio:status='PARTIAL';reason='PORTFOLIO_OBSERVED_NO_PLAN_APPROVAL'
        elif role=='trade_manager':
            data=dict(paper_opened=review.get('paper_opened') is True,portfolio_states=portfolio,
                monitoring='JOURNAL_TP_SL_ONLY',historical_positions_preserved=True)
            if not actual and portfolio:status='RESEARCH_CHECKED';reason='POSITION_STATE_OBSERVED'
        elif role=='performance':
            status='REVIEWED';reason='VERSION_MATCHED_FORWARD_OUTCOMES'
            data=dict(unique_candle_observations=unique,closed=len(outcomes),
                wins=sum(v>0 for v in outcomes),losses=sum(v<0 for v in outcomes),
                total_r=sum(outcomes),minimum_validation_closed=40,
                validation='INSUFFICIENT' if len(outcomes)<40 else 'REVIEW_REQUIRED')
        elif role=='supervisor':
            status='RESOLVED';reason=review.get('decision','WAIT')
            data=dict(final_blockers=blockers,research_owner=owner,live_allowed=False)
        reports.append(dict(agent=role,review_executed=actual is not None,review_reason=actual.get('reason') if actual else None,status=status,reason=reason,evidence=data))
    from .agents.position_coach import context as coach_context
    coach_notes=coach_context(db, review['symbol'], side=review.get('side') if review.get('side') in ('BUY','SELL') else None)
    task=dict(owner=owner,action=action,acceptance=acceptance, experiment=strategy,
        evidence=dict(blocker=primary,reference_candle=bar), result=dict(closed=len(outcomes),total_r=sum(outcomes) if outcomes else None),
        status='TRACK_ADMITTED_OUTCOME' if review.get('paper_opened') else 'OPEN',
        failed_checks=failed,closed_validation_sample=len(outcomes),automatic_promotion=False)
    # A stable task survives repeated WAITs and links to an actual research lane.
    from .entry_policies import POLICIES
    policy=next((p for key,p in [('h1_efficiency','retest_efficiency_quality'),('candle_body','candle_confirmation'),('trigger_structure','early_trigger'),
                                  ('mtf_alignment','neutral_m15'),('stop_ceiling','structural_stop')]
                 if key in failed and p in POLICIES),None)
    db.execute("""CREATE TABLE IF NOT EXISTS v3_research_tasks(
        symbol TEXT,strategy TEXT,issue TEXT,first_at TEXT,last_at TEXT,observations INTEGER,
        payload TEXT,PRIMARY KEY(symbol,strategy,issue))""")
    issue=primary+'|'+','.join(sorted(failed))
    task.update(problem=primary,experiment=policy or 'BASELINE_OBSERVATION',
                result_scope='SYMBOL_STRATEGY_HISTORY',decision='NO_AUTOMATIC_PROMOTION')
    db.execute("""INSERT INTO v3_research_tasks VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(symbol,strategy,issue) DO UPDATE SET last_at=excluded.last_at,
        observations=excluded.observations,payload=excluded.payload""",
        (review['symbol'],strategy,issue,now.isoformat(),now.isoformat(),unique,json.dumps(task)))
    messages=[dict(sender='market_scanner',recipient='strategy',issue='DATA_READINESS',
                   evidence=reports[0]['evidence']),
              dict(sender='strategy',recipient=owner,issue=primary,request=action),
              dict(sender='macro_news',recipient='strategy',issue='OBSERVED_NEWS_CLEARANCE',
                   evidence=reports[2]['evidence']),
              dict(sender='execution',recipient='risk_manager',issue='QUOTE_AND_STOP_REVIEW_STATE',
                   evidence=reports[3]['evidence']),
              dict(sender='risk_manager',recipient='supervisor',issue='PORTFOLIO_REVIEW_STATE',
                   evidence=reports[4]['evidence']),
              dict(sender='trade_manager',recipient='performance',issue='POSITION_ACCOUNTING_STATE',
                   evidence=reports[5]['evidence']),
              dict(sender='performance',recipient='strategy',issue='FORWARD_VALIDATION',
                   evidence=reports[6]['evidence']),
              dict(sender=owner,recipient='supervisor',issue='RESEARCH_ACCEPTANCE_CRITERION',request=acceptance),
              dict(sender='supervisor',recipient='all',issue='FINAL_RESOLUTION',
                   decision=review.get('decision','WAIT'),blockers=blockers)]
    LOG.info("V3_AGENT_REVIEW_COVERAGE | symbol=%s | planner_blocker=%s | "
             "reviewers_reported=%d/7 | deferred=%s | role_results=%s",
             review['symbol'], primary, sum(role in findings for role in ROLES[:-1]),
             ",".join(role for role in ROLES[:-1] if role not in findings) or "none",
             ",".join(f"{role}={finding.get('reason')}" for role, finding in findings.items()))
    payload=dict(mode='RESEARCH_REVIEW_NOT_TRADE_APPROVAL',agents=reports,messages=messages,
        reviewed_roles=list(findings), skipped_reviewers=[role for role in ROLES[:-1] if role not in findings],
        position_coach_notes=coach_notes, position_coach_scope='POSITION_OBSERVATION_ONLY', task=task,unique_candle_observations=unique,automatic_code_changes=False,
        automatic_policy_promotion=False,profitability_verified=False)
    db.execute('INSERT OR REPLACE INTO v3_research_meetings VALUES(?,?,?,?)',
        (review['symbol'],strategy,now.isoformat(),json.dumps(payload,allow_nan=False)))
    LOG.info('V3_RESEARCH_MEETING | symbol=%s | research_roles=8 | strategy=%s | blocker=%s | owner=%s | action=%s | unique_candles=%s | matched_closed=%s',
             review['symbol'],strategy,primary,owner,action,unique,len(outcomes))
    return payload

def report(db, *, limit=8):
    lines=['8 AJAN ARASTIRMA TOPLANTISI | islem onayindan ayri']
    try:
        rows=db.execute('SELECT symbol,strategy_id,at,payload FROM v3_research_meetings ORDER BY at DESC LIMIT ?',
                        (min(48,max(1,limit)),)).fetchall()
    except sqlite3.OperationalError: rows=[]
    from .candidate_watch import summary
    lines.extend(summary(db))
    if not rows:return lines+['Toplanti kaydi henuz yok.']
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_learning_decisions'").fetchone():
        lines.append("ÖĞRENME ÖRNEKLEMİ | sembol / yön / strateji / fiyatlama")
        sample_rows=db.execute("""SELECT symbol,side,strategy,fill_model,lesson FROM v3_learning_decisions d
            WHERE rowid=(SELECT max(rowid) FROM v3_learning_decisions
                         WHERE symbol=d.symbol AND side=d.side AND strategy=d.strategy AND fill_model=d.fill_model)
            ORDER BY bar DESC LIMIT 8""")
        for symbol,side,strategy,fill,raw in sample_rows:
            lesson=json.loads(raw)
            cohorts=lesson.get('cohorts',{})
            counts=cohorts.get('counts',{})
            steps='/'.join(str(counts.get(k,'-')) for k in ('symbol','side','strategy','fill','revision'))
            lines.append(f"{symbol} {side} {strategy} {fill} | kalan {steps} | "
                         f"örnek {lesson.get('sample',0)}/{lesson.get('minimum_sample',40)} | "
                         f"eksik {lesson.get('missing','-')} | aile emsali (yalnız araştırma) "
                         f"{len(cohorts.get('family_research_only_ids',[]))} | karar={lesson.get('action','-')}")
    for symbol,strategy,at,raw in rows:
        p=json.loads(raw);task=p['task']
        lines.append(f"{symbol} | {at} | {strategy}")
        lines.append(f"  Gorev: {task['owner']} > {task['action']} | {task['status']}")
        if 'reviewed_roles' in p:
            lines.append(f"  İşlem değerlendirmesi {len(p['reviewed_roles'])}/7 | çalışan: " +
                         (', '.join(p['reviewed_roles']) or 'yok') + " | atlanan: " +
                         (', '.join(p['skipped_reviewers']) or 'yok'))
        lines.append('  Kabul: '+task['acceptance'])
        lines.append(f"  Farkli mum gozlemi={p['unique_candle_observations']} | kapanan dogrulama={task['closed_validation_sample']}/40")
        if len(rows)<=8:
            lines.append('  Roller: '+', '.join(a['agent']+'='+a['status'] for a in p['agents']))
            lines.append('  Eksik: '+(', '.join(task['failed_checks']) or 'Yukaridaki engel esas alinir'))
    return lines+['Ertelenen rol degerlendirilmis/onaylanmis sayilmaz. Not yazmak ogrenme veya basari kaniti degildir.',
                  'Kod/risk otomatik degistirilmez. Degisiklikler yeni surum ve ileri PAPER kaniti gerektirir.']

