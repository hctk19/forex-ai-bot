"""Truthful coverage: current data, confirmed closed markets and unresolved faults."""
from collections import Counter
from datetime import datetime
import json
import logging
from collections.abc import Mapping

LOG=logging.getLogger(__name__)

def _state(provider,symbol,now):
    ig=getattr(provider,'ig',None) or provider
    from .market_groups import group_for
    if group_for(symbol)=='forex':
        # Reuse the existing batch; health reporting must not add 33 REST calls.
        q=getattr(getattr(ig,'_paper_quote_cache',None),'quotes',{}).get(symbol,{})
        try:
            received=datetime.fromisoformat(q['received_at'])
            if 0<=(now-received).total_seconds()<=30 and q.get('new_entry_allowed') is True:
                return dict(status='TRADEABLE',checked_at=q['received_at'],source='IG_EXISTING_BATCH')
        except (KeyError,TypeError,ValueError):pass
        return dict(status='UNKNOWN',source='NO_EXTRA_FX_HEALTH_REQUESTS')
    if not callable(getattr(type(ig),'_request',None)):return dict(status='UNKNOWN')
    cache=getattr(ig,'_scan_market_states',None)
    if not isinstance(cache,dict):cache={};ig._scan_market_states=cache
    old=cache.get(symbol)
    if old and 0<=(now-datetime.fromisoformat(old['checked_at'])).total_seconds()<300:return old
    try:
        market=ig.discover_market(symbol)
        if market is None:return dict(status='UNKNOWN')
        from urllib.parse import quote
        detail=ig._request('GET','/markets/'+quote(market.ig_epic,safe=''),version='3')
        if not isinstance(detail,Mapping):return dict(status='UNKNOWN')
        status=str((detail.get('snapshot') or {}).get('marketStatus') or 'UNKNOWN').upper()
        result=dict(status=status,checked_at=now.isoformat(),epic=market.ig_epic,
                    source='IG_MARKET_DETAIL_V3',
                    opening_hours=(detail.get('instrument') or {}).get('openingHours'))
        cache[symbol]=result
        LOG.info('V3_MARKET_STATE | symbol=%s | status=%s | checked_at=%s | broker_opening_hours=%s',
                 symbol,status,result['checked_at'],json.dumps(result['opening_hours'])[:1000])
        return result
    except Exception as exc:
        LOG.warning('V3_MARKET_STATE_CHECK_FAILED | symbol=%s | error_type=%s',symbol,type(exc).__name__)
        return dict(status='UNKNOWN')

def enrich(payload,provider,now):
    counts=Counter()
    for symbol,row in payload.get('assets',{}).items():
        health=row.get('health') or {}
        ready=all(health.get(tf,{}).get('available') is True and health[tf].get('fresh') is True
                  for tf in ('5m','15m','1h'))
        if ready:state='CURRENT_DATA';broker={}
        else:
            broker=_state(provider,symbol,now)
            state=('BROKER_CLOSED' if broker.get('status') in {'CLOSED','EDITS_ONLY','ON_AUCTION','ON_AUCTION_NO_EDITS'}
                   else 'UNRESOLVED_DATA')
        row['data_state']=state
        row['broker_state']=broker
        row['data_ready']=ready
        counts[state]+=1
        if not ready:
            LOG.info("V3_SCAN_HEALTH_ISSUE | symbol=%s | state=%s | broker=%s | M5=%s/%s | M15=%s/%s | H1=%s/%s",
                symbol,state,broker.get('status','UNKNOWN'),
                health.get('5m',{}).get('candle_at','missing'),health.get('5m',{}).get('fresh',False),
                health.get('15m',{}).get('candle_at','missing'),health.get('15m',{}).get('fresh',False),
                health.get('1h',{}).get('candle_at','missing'),health.get('1h',{}).get('fresh',False))
    summary=dict(scanned=len(payload.get('assets',{})),current_data=counts['CURRENT_DATA'],
        broker_closed=counts['BROKER_CLOSED'],unresolved_data=counts['UNRESOLVED_DATA'],
        all_current=bool(counts) and counts['CURRENT_DATA']==len(payload.get('assets',{})),
        closed_is_fresh_data=False)
    payload['data_coverage']=summary
    LOG.info('V3_SCAN_HEALTH | %s',json.dumps(summary,allow_nan=False))
    return payload

def report(payload,now):
    summary=payload.get('data_coverage')
    if not summary:return ['48 ENSTRUMAN VERI SAGLIGI','Ayrintili saglik kaydi henuz yok.']
    lines=['48 ENSTRUMAN VERI SAGLIGI',
        f"Taranan={summary['scanned']}/48 | guncel veri={summary['current_data']} | broker kapali={summary['broker_closed']} | cozulmemis veri={summary['unresolved_data']}"]
    for symbol,row in payload.get('assets',{}).items():
        h=row.get('health',{}).get('5m',{});b=row.get('broker_state',{})
        lines.append(f"{symbol}: {row.get('data_state','UNKNOWN')} | M5 UTC={h.get('candle_at','yok')} | kaynak={h.get('provider','-')}")
        if b:lines.append(f"  Broker={b.get('status')} | kontrol UTC={b.get('checked_at','dogrulanmadi')}")
    return lines+['Kapali piyasa guncel veri sayilmaz; eksik/eski mumla yeni islem acilmaz.']

