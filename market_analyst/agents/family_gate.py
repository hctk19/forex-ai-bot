"""Independent family PAPER planning followed by all seven reviewers and supervisor."""
import logging
import hashlib
import json
import os
from math import isfinite
from datetime import datetime
from .core import Candidate
from .family_entry import capture_entry_context
from .runtime import calendar_clearance
from .supervisor import review_candidate
from ..family_strategies import propose
from ..market_groups import group_blockers
from ..models import Timeframe

LOG = logging.getLogger(__name__)

def finalize_snapshot(snapshot, *, now, journal, calendar_batch=None,
                      related_events=(), news_sources_verified=False, provider=None, quote_clock=None,
                      instrument_mode=False, news_context=None,
                      entry_policy=None, quote_evidence=None):
    planner=propose
    if instrument_mode:
        from ..instrument_strategies import propose as planner
    if entry_policy is not None:
        from ..entry_lab import ExperimentJournal
        if (not instrument_mode or not isinstance(journal,ExperimentJournal)
                or journal.entry_experiment_policy!=entry_policy):
            raise ValueError("ENTRY_EXPERIMENT_ISOLATION_REQUIRED")
        base_planner=planner
        planner=lambda data,*,now:base_planner(data,now=now,entry_policy=entry_policy)
    elif quote_evidence is not None:
        raise ValueError("SHARED_QUOTE_REQUIRES_ENTRY_EXPERIMENT")
    proposal = planner(snapshot, now=now)
    proposal['evidence']['paper_rules_revision'] = 'paper_session_learning_v2'
    if instrument_mode and entry_policy is None:
        from ..input_replay import record
        record(snapshot,now)
    def measure(result):
        if journal is not None:
            from ..phase1_measurement import record_evaluation
            try:
                record_evaluation(journal.path,proposal,result,now,entry_policy or 'main')
            except (OSError,TypeError,ValueError,RuntimeError) as exc:
                LOG.warning('PAPER_PHASE1_DECISION_WRITE_FAILED | type=%s',type(exc).__name__)
            except Exception:
                LOG.warning('PAPER_PHASE1_DECISION_WRITE_FAILED',exc_info=True)

    def wait(reason):
        result = dict(symbol=proposal['symbol'], side=proposal['side'], decision='WAIT',
                      blockers=[reason], findings=[], strategy_id=proposal['strategy_id'],
                      strategy_evidence=proposal['evidence'], market_group=proposal['group'],
                      live_trading_allowed=False, telegram_live_signal_allowed=False,
                      ai_api_required=False, paper_opened=False)
        # Research still receives real news/portfolio evidence when strategy
        # rejects an entry. These observations never approve a trade.
        if instrument_mode:
            status,blocked=calendar_clearance(calendar_batch,related_events,now)
            if not news_sources_verified and not blocked:status='unknown'
            stamp=getattr(calendar_batch,'fetched_at',None)
            verified=getattr(calendar_batch,'verified',False) is True
            result['calendar_evidence']=dict(status=status,provider_verified=verified,
                age_seconds=(now-stamp).total_seconds() if verified and isinstance(stamp,datetime) and stamp.utcoffset() is not None else None)
            from ..instrument_news import validate_context
            ok,news_reason=validate_context(news_context,proposal['symbol'],now)
            result['research_news_evidence']=dict(verified=ok,reason=news_reason)
        if journal is not None:
            journal.record_review(result, now)
        LOG.info('%s | symbol=%s | strategy=%s | result=WAIT | reason=%s',
                 'V3_ENTRYLAB_DECISION' if entry_policy is not None else 'V3_FAMILY_DECISION',result['symbol'], result['strategy_id'], reason)
        checks=proposal['evidence'].get('checks',{})
        LOG.info('%s | symbol=%s | failed=%s | checks=%s',
                 'V3_ENTRYLAB_CHECKS' if entry_policy is not None else 'V3_FAMILY_CHECKS',proposal['symbol'],','.join(k for k,v in checks.items() if v is False),
                 json.dumps(checks,allow_nan=False))
        attempts=proposal['evidence'].get('attempts',())
        if attempts:
            LOG.info('%s | symbol=%s | closest_model=%s | closest_side=%s | attempts=%s',
                'V3_ENTRYLAB_ATTEMPTS' if entry_policy is not None else 'V3_INSTRUMENT_ATTEMPTS',proposal['symbol'],proposal['evidence'].get('closest_model'),
                proposal['evidence'].get('closest_side'),
                json.dumps([dict(model=a['model'],side=a['side'],passed=a['passed'],
                    failed=a['failed'],model_status=a.get('model_status','ACTIVE'),
                    **({k:a[k] for k in ('net_rr','minimum_rr') if k in a})) for a in attempts],
                    allow_nan=False))
        measure(result)
        return result
    if os.getenv('V3_REFERENCE_DEMO_ENABLED', 'false').lower() != 'true':
        return wait('FAMILY_REFERENCE_DEMO_REQUIRED')
    if journal is None:
        return wait('PAPER_JOURNAL_UNAVAILABLE')
    if not proposal['accepted']:
        return wait(proposal['reason'])
    if entry_policy is not None:
        if (not isinstance(quote_evidence,dict) or not quote_evidence.get('available')
                or quote_evidence.get('delay_status')!='REALTIME'
                or quote_evidence.get('new_entry_allowed') is not True):
            return wait('ENTRYLAB_REALTIME_QUOTE_REQUIRED')
        try:
            quote_at=datetime.fromisoformat(quote_evidence['quote_at'])
            if not 0<=(now-quote_at).total_seconds()<=30:raise ValueError()
        except (KeyError,TypeError,ValueError):
            return wait('ENTRYLAB_QUOTE_STALE_OR_UNVERIFIED')
    try:
        equity = float(os.getenv('V3_DEMO_EQUITY', '1000'))
    except (ValueError, TypeError):
        return wait('INVALID_VIRTUAL_EQUITY')
    if not isfinite(equity) or equity <= 0:
        return wait('INVALID_VIRTUAL_EQUITY')
    news_status, blocked = calendar_clearance(calendar_batch, related_events, now)
    if not news_sources_verified and not blocked:
        news_status = 'unknown'
    if instrument_mode:
        from ..instrument_news import validate_context
        news_ok,news_reason=validate_context(news_context,proposal['symbol'],now)
        if not news_ok:return wait(news_reason)
    a = proposal['atr']
    price = proposal['entry']
    bar = snapshot.get(Timeframe.M5).candles[-1]
    age = (now-bar.timestamp).total_seconds()-300
    candidate = Candidate(
        symbol=proposal['symbol'], side=proposal['side'], entry=price,
        stop=proposal['stop'], target=proposal['target'], target2=proposal['target2'],
        bid=price-.02*a, ask=price+.02*a, quote_age_seconds=age, atr=a,
        regime=proposal['regime'], trend=proposal['trend'], news_status=news_status,
        news_blocked=blocked, equity=equity, contract_value_per_price_unit=1,
        estimated_slippage=.02*a, quantity_step=.000001, minimum_quantity=.000001,
        maximum_quantity=1e12, quantity_unit='DEMO_PRICE_UNIT', reference_only=True,
        costs_verified=False, confidence=proposal['confidence'],
        news_context=news_context or {},
        entry_context=capture_entry_context(snapshot),
        strategy_id=proposal['strategy_id'], strategy_evidence=proposal['evidence'],
        paper_metrics=journal.feedback(proposal['symbol'], proposal['side'], proposal['regime'],
                                       strategy_id=proposal['strategy_id']))
    cost_evidence=dict(available=False,applied=False,fill_model='REFERENCE_ASSUMED',
                       reason='QUOTE_PROVIDER_UNAVAILABLE',costs_verified=False)
    if provider is not None or quote_evidence is not None:
        from ..paper_costs import capture_quote,apply_quote
        observed=(dict(quote_evidence) if quote_evidence is not None else
                  capture_quote(provider,snapshot,now,allow_http=True,clock=quote_clock))
        if quote_clock is not None:
            now=datetime.fromisoformat(observed['at'])
            rechecked=planner(snapshot,now=now)
            if not rechecked['accepted']:
                journal.record_quote_evidence(observed,now)
                return wait(rechecked['reason'])
            if instrument_mode:
                news_ok,news_reason=validate_context(news_context,proposal['symbol'],now)
                if not news_ok:return wait(news_reason)
            age=(now-bar.timestamp).total_seconds()-300
            updated_news,updated_blocked=calendar_clearance(calendar_batch,related_events,now)
            if not news_sources_verified and not updated_blocked:
                updated_news='unknown'
            from dataclasses import replace
            candidate=replace(candidate,quote_age_seconds=age,news_status=updated_news,news_blocked=updated_blocked,
                strategy_evidence={**rechecked['evidence'],'paper_rules_revision':'paper_session_learning_v2'})
        journal.record_quote_evidence(observed,now)
        candidate,cost_evidence=apply_quote(candidate,observed)
        from dataclasses import replace
        candidate=replace(candidate,paper_metrics=journal.feedback(candidate.symbol,candidate.side,candidate.regime,
            strategy_id=candidate.strategy_id,fill_model=cost_evidence['fill_model']))
        if cost_evidence.get('entry_veto'):
            result=wait(cost_evidence['reason'])
            result['cost_evidence']=cost_evidence
            return result
    LOG.info('V3_ENTRY_COST_MODEL | symbol=%s | model=%s | evidence=%s',
             candidate.symbol,cost_evidence['fill_model'],json.dumps(cost_evidence,allow_nan=False))
    outside_profile = proposal['evidence'].get('session', {}).get('active') is False
    if instrument_mode and outside_profile and not (cost_evidence.get('fill_model') == 'OBSERVED_SPREAD'
            and cost_evidence.get('new_entry_allowed') is True and cost_evidence.get('applied') is True):
        return wait('OFF_PROFILE_REQUIRES_REALTIME_OPEN_QUOTE')
    if instrument_mode:
        from dataclasses import replace
        candidate=replace(candidate,portfolio_context=journal.instrument_portfolio_context(candidate.symbol))
    if instrument_mode and entry_policy is None:
        from ..paper_learning import prior_closes, validated_lessons, cohort_evidence
        previous = snapshot.get(Timeframe.M5).candles[-2]
        history = prior_closes(journal.path, candidate, now, cost_evidence['fill_model'])
        candidate, needs_confirmation = validated_lessons(candidate, history, bar, previous)
        candidate.strategy_evidence['paper_learning_v1']['fill_model'] = cost_evidence['fill_model']
        candidate.strategy_evidence['paper_learning_v1']['cohorts'] = cohort_evidence(
            journal.path,candidate,now,cost_evidence['fill_model'])
        if needs_confirmation:
            proposal = dict(proposal, evidence=candidate.strategy_evidence)
            return wait('PAPER_HISTORY_REQUIRES_BREAK_CLOSE')
    review = review_candidate(candidate)
    stamp=getattr(calendar_batch,'fetched_at',None)
    provider_verified=getattr(calendar_batch,'verified',False) is True
    calendar_age=((now-stamp).total_seconds() if provider_verified and isinstance(stamp,datetime)
                  and stamp.utcoffset() is not None else None)
    review['calendar_evidence']=dict(status=candidate.news_status,
        provider_verified=provider_verified,
        age_seconds=round(calendar_age,2) if calendar_age is not None else None,
        maximum_age_seconds=600,news_sources_verified=bool(news_sources_verified))
    reasons, policy = group_blockers(candidate, candidate)
    if reasons:
        review['decision'] = 'WAIT'
        review['blockers'].extend(reasons)
    review.update(strategy_id=candidate.strategy_id, strategy_evidence=candidate.strategy_evidence,
                  market_group=proposal['group'], group_policy=policy)
    if instrument_mode:review['instrument_news']=candidate.news_context
    review['entry_audit'] = dict(
        strategy_id=candidate.strategy_id, setup=proposal['reason'],
        reference_candle_at=bar.timestamp.isoformat(), reference_close=price,
        reference_age_seconds=age, atr=a, trend=candidate.trend,
        confidence=candidate.confidence, confidence_is_probability=False,
        planned_entry=price, simulated_entry=candidate.ask if candidate.side=='BUY' else candidate.bid,
        assumed_costs=True, timeframe_candles=candidate.entry_context,
        instrument_news=candidate.news_context,portfolio_context=candidate.portfolio_context,
        strategy_evidence=candidate.strategy_evidence,cost_evidence=cost_evidence,
        exit_spread_assumption='ENTRY_HALF_SPREAD_HELD_CONSTANT' if cost_evidence.get('applied') else 'LEGACY_REFERENCE_LEVELS')
    risk = next((f['metrics'] for f in review.get('findings', [])
                 if f['agent']=='risk_manager' and 'entry_reference' in f['metrics']), None)
    if instrument_mode and risk:
        from ..paper_learning import micro_lot
        exposure = micro_lot(candidate, risk)
        review['entry_audit']['micro_lot_scenario'] = exposure
        minimum_loss = exposure.get('minimum_stop_usd')
        if minimum_loss is not None and minimum_loss > risk['risk_budget']:
            review['decision'] = 'WAIT'
            review['blockers'].append('MINIMUM_CONTRACT_STOP_EXCEEDS_PAPER_BUDGET')
    history = {tf.value: [dict(at=b.timestamp.isoformat(),open=b.open,high=b.high,
                              low=b.low,close=b.close) for b in snapshot.get(tf).candles[-96:]]
               for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1)}
    review['entry_audit']['strategy_history'] = history
    review['entry_audit']['providers'] = {tf.value:snapshot.get(tf).provider
                                        for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1)}
    review['entry_audit']['strategy_input_sha256'] = hashlib.sha256(
        json.dumps(history,sort_keys=True,allow_nan=False).encode()).hexdigest()
    if entry_policy is not None:review['entry_experiment']=proposal['evidence']['entry_experiment']
    review['paper_opened'] = journal.open(candidate, review, now, queue_notification=entry_policy is None)
    if review['decision']=='PAPER_CANDIDATE' and not review['paper_opened']:
        review['decision']='WAIT'
        review['blockers']=[journal.last_admission_reason or 'PAPER_ADMISSION_BLOCKED']
    # Portfolio vetoes occur after peer review, so record the actual final resolution.
    if review['blockers']:
        review['collaboration']['rounds'][-1]['messages'].append(dict(
            sender='supervisor', recipient='all', issue='FINAL_ADMISSION_VETO',
            action=dict(decision='WAIT', blockers=review['blockers'])))
    journal.record_review(review, now)
    if review['paper_opened']:
        journal.consider_team_experiments(candidate, review, now)
    LOG.info('%s | symbol=%s | strategy=%s | setup=%s | result=%s | paper_opened=%s | blockers=%s',
             'V3_ENTRYLAB_DECISION' if entry_policy is not None else 'V3_FAMILY_DECISION',candidate.symbol, candidate.strategy_id, proposal['reason'], review['decision'],
             review['paper_opened'], ','.join(review['blockers']))
    measure(review)
    return review


