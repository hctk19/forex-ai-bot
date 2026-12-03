"""Explicit peer messages between deterministic agents; no LLM or self-modifying code."""
from math import isfinite
from .core import Finding

def feedback_round(candidate, findings):
    by_name = {f.agent: f for f in findings}
    for name in ('market_scanner', 'macro_news', 'execution'):
        by_name.setdefault(name, Finding(name, False, 'AGENT_REPORT_UNAVAILABLE'))
    messages = []
    def send(sender, recipient, issue, action):
        messages.append(dict(sender=sender, recipient=recipient, issue=issue, action=action))
    for finding in findings:
        if not finding.passed:
            send(finding.agent, 'supervisor', finding.reason, 'VETO_PAPER_ENTRY')
    if not by_name['market_scanner'].passed:
        send('market_scanner', 'strategy', 'MARKET_EVIDENCE_UNUSABLE', 'WAIT_FOR_CURRENT_DATA')
    if not by_name['macro_news'].passed:
        send('macro_news', 'strategy', 'CALENDAR_RISK_UNRESOLVED', 'DO_NOT_OVERRIDE_NEWS_VETO')
    execution = by_name['execution'].metrics
    if execution.get('stop_atr') is not None:
        send('execution', 'risk_manager', 'STOP_AND_ENTRY_DISTANCE_AUDIT',
             {'stop_atr': execution['stop_atr'], 'entry_distance_atr': execution.get('entry_distance_atr')})
    metrics = candidate.paper_metrics if isinstance(candidate.paper_metrics, dict) else {}
    cohort = metrics.get('cohort', {})
    cohort = cohort if isinstance(cohort, dict) else {}
    sample, mean = cohort.get('sample', 0), cohort.get('mean_r')
    if sample and isinstance(mean, (int, float)) and isfinite(mean) and mean < 0:
        send('performance', 'strategy', 'NEGATIVE_MATCHED_COHORT',
             {'sample': sample, 'mean_r': mean, 'instruction': 'TEST_FILTER_IN_SEPARATE_PAPER_LAB'})
        send('strategy', 'performance', 'FILTER_HYPOTHESES',
             ['confidence_72', 'stop_atr_125', 'family_confirmation_v1'])
    if candidate.strategy_id.startswith(('family_v2_','instrument_v1_')):
        send('strategy', 'risk_manager', 'FAMILY_SPECIFIC_PLAN',
             dict(strategy_id=candidate.strategy_id, evidence=candidate.strategy_evidence))
        send('performance', 'supervisor', 'VERSIONED_FORWARD_VALIDATION',
             dict(strategy_id=candidate.strategy_id, matched_cohort=cohort,
                  automatic_promotion=False))
    if candidate.strategy_id.startswith('instrument_v1_'):
        send('macro_news','strategy','INSTRUMENT_NEWS_ROUTING',
             dict(coverage=candidate.news_context.get('source_coverage'),
                  digest=candidate.news_context.get('digest'),no_direction_from_headline=True))
        send('strategy','execution','INSTRUMENT_ENTRY_PROOF',
             dict(setup=candidate.strategy_evidence.get('setup'),
                  countertrend=candidate.strategy_evidence.get('countertrend'),
                  actual_h1_trend=candidate.trend,
                  profile_fingerprint=candidate.strategy_evidence.get('profile_fingerprint')))
        send('trade_manager','risk_manager','SHARED_CURRENCY_EXPOSURE',
             candidate.portfolio_context)
        send('performance','all','RESEARCH_NOTE_REQUIRED',
             dict(test='MATCHED_VERSION_SYMBOL_SIDE_REGIME_COST_MODEL',
                  tune_automatically=False,required_closed=30))
    coaching = metrics.get('position_coach')
    if coaching:
        send('performance','position_coach','MATCHED_POSITION_LESSONS',{'symbol':candidate.symbol})
        send('position_coach','strategy','REVIEW_MATCHED_POSITION_PATHS',coaching)
        send('position_coach','trade_manager','COMPARE_EXIT_BEHAVIOR',coaching)
    trials=metrics.get('exit_trials')
    if isinstance(trials,dict):
        send('performance','strategy','MATCHED_EXIT_COMPARISON',
             dict(matched_closed=trials.get('matched_closed',0),arms=trials.get('arms',{})))
        send('strategy','supervisor','FORWARD_VALIDATION_REQUIRED',
             dict(minimum_matched=40,automatic_policy_promotion=False,
                  decision='KEEP_FROZEN_POLICY'))
    send('trade_manager', 'performance', 'OUTCOME_ACCOUNTING',
         'COUNT_ONLY_RESOLVED_TRADES_KEEP_OPEN_AND_AMBIGUOUS_SEPARATE')
    send('risk_manager', 'supervisor', 'CAPITAL_AUTHORITY',
         'NO_BROKER_ORDERS_NO_RISK_INCREASE_NO_AUTOMATIC_POLICY_PROMOTION')
    send('supervisor', 'all', 'PEER_REVIEW_RESOLUTION',
         'WAIT' if any(not f.passed for f in findings) else 'PAPER_ONLY_WITH_FROZEN_POLICY')
    return dict(mode='DETERMINISTIC_PEER_FEEDBACK', llm_calls=0,
                agents=[f.agent for f in findings]+['supervisor']+(['position_coach'] if coaching else []),
                rounds=[{'stage': 'independent_review', 'reports': len(findings)},
                        {'stage': 'peer_feedback', 'messages': messages}],
                automatic_code_changes=False, automatic_policy_promotion=False)
