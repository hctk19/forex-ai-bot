"""Four independent paper queues and explicit data/decision coverage. No signal quota."""
from collections import deque
from datetime import timedelta
from math import isfinite
import os
from .assets import PROFILES
from .models import Decision, Timeframe

GROUPS = ('forex', 'metals', 'energy', 'indices')
LABELS = {'forex':'FOREX', 'metals':'METALLER', 'energy':'ENERJI', 'indices':'ENDEKSLER', 'unknown':'DIGER'}
_CLASS_GROUP = {'forex':'forex', 'metal':'metals', 'energy':'energy', 'index':'indices'}

def group_for(symbol):
    profile = PROFILES.get(symbol)
    return _CLASS_GROUP.get(profile.asset_class.value, 'unknown') if profile else 'unknown'

def group_policy(symbol):
    profile = PROFILES.get(symbol)
    group = group_for(symbol)
    prefix = 'V3_GROUP_'+group.upper()+'_'
    def number(name, default, low, high):
        try:
            v = float(os.getenv(prefix+name, str(default)))
            return max(low, min(high, v)) if isfinite(v) else default
        except (ValueError, TypeError):
            return default
    base_rr = max(1.5, float(profile.minimum_rr)) if profile else 1.5
    return dict(group=group, minimum_rr=number('MIN_RR', base_rr, base_rr, 10),
                minimum_confidence=number('MIN_CONFIDENCE', 64, 64, 100),
                maximum_spread_to_stop=number('MAX_SPREAD_TO_STOP', .15, .001, .15),
                maximum_open=int(number('MAX_OPEN', 2 if group=='forex' else 1, 1, 5)),
                active_sessions=list(profile.active_sessions) if profile else [])

def interleave_candidates(pending):
    queues = {g:deque() for g in GROUPS+('unknown',)}
    for item in sorted(pending, key=lambda x: (
            x['analysis'].decision not in {Decision.BUY, Decision.SELL},
            -float(getattr(x['analysis'], 'confidence', 0)))):
        queues[group_for(getattr(item['analysis'], 'asset', ''))].append(item)
    result = []
    while any(queues.values()):
        for q in queues.values():
            if q:
                result.append(q.popleft())
    return result


def refresh_scan_order(profiles, now, *, repair_priority=None):
    """Rotate non-FX retry priority; all profiles still receive full analysis."""
    buckets = {group:[] for group in GROUPS+('unknown',)}
    for profile in profiles:
        buckets[group_for(profile.symbol)].append(profile)
    slot = int(now.timestamp()) // 300
    for group in ('forex','metals','energy','indices'):
        if group=='forex' and os.getenv('V3_INSTRUMENT_STRATEGIES_ENABLED','false').lower()!='true':continue
        items = buckets[group]
        if items:
            offset = (slot*(8 if group=='forex' else 2)) % len(items)
            rotated = items[offset:]+items[:offset]
            if repair_priority:
                lead = max(rotated, key=lambda item: repair_priority.get(item.symbol, 0))
                if lead.symbol in repair_priority:
                    rotated.remove(lead)
                    rotated.insert(0, lead)
            buckets[group] = rotated
    queues = [deque(items) for items in buckets.values()]
    result = []
    while any(queues):
        for queue in queues:
            if queue:
                result.append(queue.popleft())
    return tuple(result)

def group_blockers(candidate, analysis):
    policy = group_policy(candidate.symbol)
    if policy['group'] == 'unknown':
        return [], policy
    entry = max(candidate.entry,candidate.ask) if candidate.side=='BUY' else min(candidate.entry,candidate.bid)
    friction = candidate.estimated_slippage+candidate.extra_cost_price_units
    loss = abs(entry-candidate.stop)+friction
    gain = ((candidate.target-entry) if candidate.side=='BUY' else (entry-candidate.target))-friction
    rr = gain/loss if loss>0 else 0
    blockers = []
    if float(analysis.confidence) < policy['minimum_confidence']:
        blockers.append('GROUP_CONFIDENCE_THRESHOLD')
    if rr < policy['minimum_rr']:
        blockers.append('GROUP_NET_RR_THRESHOLD')
    distance = abs(candidate.entry-candidate.stop)
    if distance <= 0 or (candidate.ask-candidate.bid)/distance > policy['maximum_spread_to_stop']:
        blockers.append('GROUP_SPREAD_THRESHOLD')
    return blockers, dict(policy, net_rr=rr)

def reference_health(snapshot, now):
    from .candle_health import SECONDS, series_health
    return {tf.value:series_health(getattr(snapshot,'series',{}).get(tf) if snapshot is not None else None,
                getattr(snapshot,'symbol',None),tf,now) for tf in SECONDS}

def repair_reference_snapshot(profile, provider, snapshot, now, attempts):
    """Retry through the existing budget/session/source guards, before re-analysis."""
    group = group_for(profile.symbol)
    health = reference_health(snapshot,now)
    h = health.get('5m',{})
    if all(row.get('valid') is True for row in health.values()):
        return snapshot, {'status':'NOT_NEEDED'}
    if group=='forex' or group=='unknown' or not hasattr(provider,'refresh_m5'):
        return snapshot, {'status':'REFRESH_NOT_AVAILABLE'}
    from .commodity_store import CommodityCandleStore
    ig=getattr(provider,'ig',None)
    if isinstance(getattr(ig,'candle_store',None),CommodityCandleStore):
        from .primary_history_repair import repair_snapshot
        try:
            return repair_snapshot(provider,snapshot,now,attempts,group)
        except Exception as exc:
            return snapshot,dict(status='PRIMARY_REPAIR_FAILED',error_type=type(exc).__name__)
    if h.get('valid'):
        return snapshot,dict(status='PRIMARY_REPAIR_UNAVAILABLE')
    if attempts.get(group,0)>=2:
        return snapshot, {'status':'GROUP_REFRESH_BUDGET_WAIT'}
    attempts[group] = attempts.get(group,0)+1
    try:
        expected = now.replace(second=0,microsecond=0)-timedelta(minutes=now.minute%5+5)
        result = provider.refresh_m5((profile.symbol,),expected)
        if profile.symbol not in result.get('updated',()):
            return snapshot, {'status':'PROVIDER_REFRESH_NOT_CONFIRMED'}
        # Rebuild all original timeframes through the existing normalization and
        # price-family checks. Never splice a proxy candle into an old analysis.
        from .runner import build_provider_snapshot
        refreshed = build_provider_snapshot(profile.symbol,provider,timeframes=tuple(snapshot.series))
        fresh = all(row.get('valid') is True for row in reference_health(refreshed,now).values())
        return (refreshed if fresh else snapshot), {'status':'REFRESHED' if fresh else 'STILL_STALE_AFTER_REFRESH'}
    except Exception as exc:
        return snapshot, {'status':'REFRESH_FAILED','error_type':type(exc).__name__}

def blocker_codes(reasons):
    return [str(r).split(':',1)[0].strip() for r in reasons]

def reason_text(reasons):
    return 'Ajan kontrolu: '+', '.join(blocker_codes(reasons)) if reasons else 'Beklemede; uygun yon/kurulum olusmadi.'

def coverage_payload(profiles, pending, unavailable, now):
    from .candle_continuity import enabled
    continuity_enabled = enabled()
    by_symbol = {x['profile'].symbol:x for x in pending}
    groups = {g:dict(scanned=0,analysed=0,directional=0,paper_opened=0,data_issues=0,blockers={}) for g in GROUPS}
    assets = {}
    for profile in profiles:
        symbol = profile.symbol
        group = group_for(symbol)
        item = by_symbol.get(symbol)
        stat = groups.setdefault(group,dict(scanned=0,analysed=0,directional=0,paper_opened=0,data_issues=0,blockers={}))
        stat['scanned'] += 1
        if item is None:
            code = 'DATA_UNAVAILABLE' if symbol in unavailable else 'ANALYSIS_NOT_RECORDED'
            row = dict(group=group,stage='data_or_analysis',blockers=[code],health={})
            if continuity_enabled and symbol in unavailable:
                row["data_unavailable_cause"] = unavailable[symbol]
        else:
            analysis = item['analysis']
            stat['analysed'] += 1
            final = item.get('v3_group_result') or {}
            side = final.get('side') if final.get('strategy_id','').startswith(('family_v2_','instrument_v1_')) else analysis.decision.value
            stat['directional'] += int(side in {'BUY','SELL'})
            diagnostic = item.get('diagnostic') or {}
            codes = blocker_codes(final.get('blockers') or [diagnostic.get('blocked_at') or 'NO_DIRECTION'])
            if final.get('paper_opened'):
                codes = []
                stat['paper_opened'] += 1
            health = reference_health(item.get('snapshot'),now)
            from .family_strategies import _validated
            _,integrity_error=_validated(item.get('snapshot'),now)
            row = dict(group=group,stage='paper_opened' if final.get('paper_opened') else 'waiting',
                       decision=side,confidence=final.get('entry_audit',{}).get('confidence',analysis.confidence),
                       legacy_decision=analysis.decision.value,
                       strategy_id=final.get('strategy_id','legacy_v3'),
                       strategy_evidence=final.get('strategy_evidence',{}),
                       blockers=codes,health=health,integrity_error=integrity_error,repair=item.get('group_repair',{}),
                       reference_diagnostics=final.get('reference_diagnostics',{}),
                       final_decision=final.get('decision'),
                       group_policy=final.get('group_policy',{}),
                       agent_findings=[dict(agent=f.get('agent'),passed=f.get('passed'),reason=f.get('reason'))
                                       for f in final.get('findings',())])
            if continuity_enabled:
                from .candle_health import series_health
                evaluated_at = item.get("now") or now
                row["data_evaluated_at"] = evaluated_at.isoformat()
                snapshot = item.get("snapshot")
                row["candle_continuity_health"] = {
                    tf.value: series_health(getattr(snapshot, "series", {}).get(tf), symbol, tf,
                                            evaluated_at, collect_closed_stamps=True)
                    for tf in (Timeframe.M5, Timeframe.M15)
                }
        if (row.get('integrity_error') or not all(row['health'].get(tf,{}).get('valid') is True
                for tf in ('5m','15m','1h'))):
            stat['data_issues'] += 1
        for code in row['blockers']:
            stat['blockers'][code] = stat['blockers'].get(code,0)+1
        assets[symbol] = row
    return dict(at=now.isoformat(),groups=groups,assets=assets,signal_quota=False)
