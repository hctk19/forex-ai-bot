from .core import Finding, positive_finite

def evaluate(c):
    if c.target2 is not None and (not positive_finite(c.target2) or
            (c.side == 'BUY' and c.target2 <= c.target) or
            (c.side == 'SELL' and c.target2 >= c.target)):
        return Finding('strategy', False, 'INVALID_SECOND_TARGET')
    if c.side == "BUY" and not (c.stop < c.entry < c.target):
        return Finding("strategy", False, "INVALID_BUY_LEVEL_ORDER")
    if c.side == "SELL" and not (c.target < c.entry < c.stop):
        return Finding("strategy", False, "INVALID_SELL_LEVEL_ORDER")
    regime = c.regime.lower()
    if regime in {"unknown", "news_driven", "manipulation", "compression"}:
        return Finding("strategy", False, "UNSUPPORTED_OR_UNCONFIRMED_REGIME")
    if regime in {"strong_trend", "weak_trend", "breakout", "expansion"}:
        if c.trend.lower() not in ({"bullish"} if c.side == "BUY" else {"bearish"}):
            return Finding("strategy", False, "TREND_NOT_ALIGNED")
    elif regime not in {"range", "mean_reversion"}:
        return Finding("strategy", False, "UNRECOGNIZED_REGIME")
    if c.strategy_id.startswith('instrument_v1_'):
        from ..instrument_profiles import get_profile
        from datetime import datetime
        p=get_profile(c.symbol)
        e=c.strategy_evidence
        setup=e.get('setup')
        checks=e.get('checks',{})
        from ..entry_policies import strategy_id
        experiment=e.get('entry_experiment')
        expected=strategy_id(p,setup,experiment)
        variant=e.get('entry_variant')
        variants={'INSIDE_BAR_BREAK':('_inside_break','inside_bar_break_close'),
                  'EMA_WICK_RECLAIM':('_wick','ema_wick_rejection_close'),
                  'TWO_BAR_FOLLOW_THROUGH':('_two_bar','two_bar_follow_through'),
                  'OPENING_RETEST_CLOSE':('_or_retest_close','trigger_structure')}
        if variant and experiment is None:
            if variant not in variants or expected is None or not checks.get(variants[variant][1]):
                return Finding('strategy',False,'ENTRY_VARIANT_PROOF_MISSING')
            expected+=variants[variant][0]
        session=e.get('session',{})
        off_profile_verified=(session.get('active') is False and c.reference_only
            and c.cost_evidence.get('new_entry_allowed') is True
            and c.cost_evidence.get('fill_model')=='OBSERVED_SPREAD')
        if experiment is not None and not c.reference_only:
            return Finding('strategy',False,'ENTRY_EXPERIMENT_PAPER_ONLY')
        if (setup not in p.playbooks or expected is None or c.strategy_id!=expected
                or e.get('profile_fingerprint')!=p.fingerprint
                or not checks or not all(v is True for v in checks.values())
                or not (session.get('active') is True or off_profile_verified)
                or not positive_finite(c.atr,e.get('minimum_rr'),e.get('net_rr'))
                or e['minimum_rr']<p.minimum_rr or e['net_rr']<e['minimum_rr']):
            return Finding('strategy',False,'INSTRUMENT_EVIDENCE_INVALID')
        try:
            if datetime.fromisoformat(e['evaluated_at']).utcoffset() is None:raise ValueError()
        except (TypeError,KeyError,ValueError):
            return Finding('strategy',False,'INSTRUMENT_EVIDENCE_TIME_INVALID')
        if setup in {'range_reversal','countertrend_reclaim'}:
            required=('confirmed_zone','liquidity_sweep','two_closed_reclaims','trigger_structure','reversal_trend_ceiling')
            if regime!='mean_reversion' or not all(checks.get(k) is True for k in required):
                return Finding('strategy',False,'RECLAIM_PROOF_INCOMPLETE')
        if setup=='countertrend_reclaim':
            required=('opposing_h1_trend','h1_deceleration')
            opposite='bearish' if c.side=='BUY' else 'bullish'
            if (c.trend!=opposite or not e.get('countertrend') or
                    not all(checks.get(k) is True for k in required)):
                return Finding('strategy',False,'COUNTERTREND_PROOF_INCOMPLETE')
        return Finding('strategy',True,'INSTRUMENT_MODEL_CONFIRMED',
                       dict(regime=regime,strategy_id=c.strategy_id,**e))
    if c.strategy_id != 'legacy_v3':
        from ..family_strategies import VERSION, PARAMETERS
        from ..market_groups import group_for
        group = group_for(c.symbol)
        if c.strategy_id != VERSION+'_'+group or group not in PARAMETERS:
            return Finding('strategy', False, 'UNKNOWN_STRATEGY_VERSION')
        evidence = c.strategy_evidence
        if (not isinstance(evidence, dict) or not evidence.get('setup')
                or not positive_finite(c.atr)
                or not positive_finite(evidence.get('minimum_rr'), evidence.get('net_rr'))
                or evidence['net_rr'] < evidence['minimum_rr']):
            return Finding('strategy', False, 'FAMILY_STRATEGY_EVIDENCE_INVALID')
        return Finding('strategy', True, 'FAMILY_PLAN_CONFIRMED',
                       dict(regime=regime, strategy_id=c.strategy_id, **evidence))
    return Finding("strategy", True, "REGIME_COMPATIBLE", {"regime": regime})


