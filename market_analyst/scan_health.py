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
    # Reuse the independent broker quote batch for every asset. No status fanout.
    q=getattr(getattr(ig,'_paper_quote_cache',None),'quotes',{}).get(symbol,{})
    try:
        received=datetime.fromisoformat(q['received_at'])
        status=str(q.get('market_status') or ('TRADEABLE' if q.get('new_entry_allowed') is True else 'UNKNOWN')).upper()
        if 0<=(now-received).total_seconds()<=120 and status!='UNKNOWN':
            return dict(status=status,checked_at=q['received_at'],source='IG_EXISTING_BATCH')
    except (KeyError,TypeError,ValueError):pass
    cache=getattr(ig,'_scan_market_states',None)
    old=cache.get(symbol) if isinstance(cache,dict) else None
    if old and 0<=(now-datetime.fromisoformat(old['checked_at'])).total_seconds()<300:
        return old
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

def _continuity_market(provider, symbol, broker, evaluated_at):
    """Reuse verified market status even if a quote retry cleared the price cache."""
    ig = getattr(provider, "ig", None) or provider
    quote = getattr(getattr(ig, "_paper_quote_cache", None), "quotes", {}).get(symbol, {})
    saved = (getattr(ig, "_scan_market_states", None) or {}).get(symbol, {})
    live = dict(status=quote.get("market_status"), source="IG_EXISTING_BATCH",
                checked_at=quote.get("received_at"))
    best_age = 121
    best = ("UNKNOWN", {})
    for evidence in (live, saved, broker):
        status = evidence.get("status")
        if status in {"TRADEABLE", "DEAL_NO_EDIT"}:
            market = "OPEN"
        elif status in {"CLOSED", "EDITS_ONLY", "ON_AUCTION", "ON_AUCTION_NO_EDITS"}:
            market = "CLOSED"
        else:
            continue
        try:
            age = abs((datetime.fromisoformat(evidence["checked_at"]) - evaluated_at).total_seconds())
        except (KeyError, TypeError, ValueError):
            continue
        if age <= 120 and age < best_age:
            best_age = age
            best = (market, evidence)
    return best


def enrich(payload,provider,now):
    from .scan_availability import cached_status, record
    from . import candle_continuity
    continuity_enabled = candle_continuity.enabled()
    import sqlite3
    counts=Counter()
    samples=[]
    candle_samples=[]
    for symbol,row in payload.get('assets',{}).items():
        health=row.get('health') or {}
        ready=(not row.get('integrity_error') and all(health.get(tf,{}).get('available') is True
                  and health[tf].get('fresh') is True and health[tf].get('valid') is True
                  for tf in ('5m','15m','1h')))
        if ready:state='CURRENT_DATA';broker={}
        else:
            broker=_state(provider,symbol,now)
            state=('BROKER_CLOSED' if broker.get('status') in {'CLOSED','EDITS_ONLY','ON_AUCTION','ON_AUCTION_NO_EDITS'}
                   else 'UNRESOLVED_DATA')
        row['data_state']=state
        row['broker_state']=broker
        row['data_ready']=ready
        status = broker.get("status") or cached_status(provider,symbol,now)
        sample = "UNKNOWN"
        if status in {"TRADEABLE","DEAL_NO_EDIT"}:
            sample = "READY" if ready else "MISSED"
        elif status in {"CLOSED","EDITS_ONLY","ON_AUCTION","ON_AUCTION_NO_EDITS"}:
            sample = "CLOSED"
        samples.append((symbol,sample))
        if continuity_enabled:
            evaluated_at = datetime.fromisoformat(row["data_evaluated_at"]) if row.get("data_evaluated_at") else now
            market, evidence = _continuity_market(provider, symbol, broker, evaluated_at)
            candle_health = row.pop("candle_continuity_health", {})
            candle_samples.append((symbol, market, candle_health, evidence, row.get("repair") or {},
                                   evaluated_at, row.get("data_unavailable_cause")))
        counts[state]+=1
        LOG.info('V3_ASSET_DATA_HEALTH | %s',json.dumps(dict(symbol=symbol,state=state,
                 timeframes=health,broker=broker,integrity_error=row.get('integrity_error'),blockers=row.get('blockers',[])),allow_nan=False))
    summary=dict(scanned=len(payload.get('assets',{})),current_data=counts['CURRENT_DATA'],
        broker_closed=counts['BROKER_CLOSED'],unresolved_data=counts['UNRESOLVED_DATA'],
        resolved=counts['CURRENT_DATA']+counts['BROKER_CLOSED'],
        all_resolved=bool(counts) and not counts['UNRESOLVED_DATA'],
        all_current=bool(counts) and counts['CURRENT_DATA']==len(payload.get('assets',{})),
        closed_is_fresh_data=False)
    path = getattr(getattr(provider, 'analysis_split', None), 'path', None)
    if path:
        try:
            payload['availability_24h'] = record(path, samples, now)
            LOG.info('V3_OPEN_SCAN_AVAILABILITY | %s',json.dumps(payload['availability_24h']))
        except sqlite3.Error as exc:
            LOG.warning('V3_AVAILABILITY_STORAGE_FAILED | reason=%s',type(exc).__name__)
    if path and continuity_enabled:
        try:
            candle_continuity.record(path, candle_samples, now)
            day = now.astimezone(candle_continuity.ISTANBUL).date().isoformat()
            payload["candle_continuity"] = candle_continuity.daily(path, day)
            payload["candle_continuity_day"] = day
            report_rows = payload["candle_continuity"]
            metrics = [metric for frames in report_rows.values() for metric in frames.values()]
            LOG.info("PAPER_CANDLE_CONTINUITY | %s", json.dumps(dict(
                day=day, symbols=len(report_rows), tested_open=sum(m["tested_open"] for m in metrics),
                missing=sum(m["missing_first_check"] for m in metrics),
                recovered=sum(m["recovered"] for m in metrics),
                market_unknown=sum(m["market_unknown"] for m in metrics),
                data_unverified=sum(m["data_unverified"] for m in metrics))))
        except sqlite3.Error as exc:
            LOG.warning("PAPER_CANDLE_CONTINUITY_STORAGE_FAILED | reason=%s", type(exc).__name__)
    payload['data_coverage']=summary
    LOG.info('V3_SCAN_HEALTH | %s',json.dumps(summary,allow_nan=False))
    return payload

def report(payload,now):
    summary=payload.get('data_coverage')
    if not summary:return ['48 ENSTRUMAN VERI SAGLIGI','Ayrintili saglik kaydi henuz yok.']
    lines=['48 ENSTRUMAN VERI SAGLIGI',
        f"Taranan={summary['scanned']}/48 | guncel ve eksiksiz veri={summary['current_data']} | broker kapali={summary['broker_closed']} | cozulmemis veri={summary['unresolved_data']}"]
    for symbol,row in payload.get('assets',{}).items():
        h=row.get('health',{}).get('5m',{});b=row.get('broker_state',{})
        lines.append(f"{symbol}: {row.get('data_state','UNKNOWN')} | M5 UTC={h.get('candle_at','yok')} | kaynak={h.get('provider','-')}")
        failures=[tf+': '+str(info.get('reason','DOGRULANMADI')) for tf,info in row.get('health',{}).items() if info.get('valid') is not True]
        a = payload.get('availability_24h', {}).get(symbol)
        if a and a['open_scans']:
            pct = 100 * (1 - a['missed']/a['open_scans'])
            lines.append(f"  Son 24s acik tarama={a['open_scans']} | kayip={a['missed']} | guncel=%{pct:.1f} | en uzun gozlenen kesinti={a['longest_observed_gap_seconds']//60} dk")
            recovery = a.get('last_recovery_seconds')
            if recovery is not None:
                lines.append(f"  Doğrulanmış veri toparlanması: {recovery // 60} dk | örnek={a.get('recoveries',0)}")
        for tf, metric in payload.get("candle_continuity", {}).get(symbol, {}).items():
            total = metric["tested_open"]
            pct = metric["continuity_pct"]
            pct_text = f"%{pct:.1f}" if pct is not None else "ölçülemedi"
            lines.append(f"  {tf} mum sürekliliği ({payload['candle_continuity_day']} TSİ): {pct_text}"
                         f" | ilk kontrolde {metric['present_first_check']}/{total}"
                         f" | eksik={metric['missing_first_check']} | sonradan gelen={metric['recovered']}"
                         f" | kapalı={metric['broker_closed']} | teyitsiz={metric['market_unknown'] + metric['data_unverified']}")
        if failures:lines.append('  Veri engeli: '+'; '.join(failures))
        if row.get('integrity_error'):lines.append('  Butunluk: '+row['integrity_error'])
        if b:lines.append(f"  Broker={b.get('status')} | kontrol UTC={b.get('checked_at','dogrulanmadi')}")
    return lines+['Kapali piyasa guncel veri sayilmaz; eksik/eski mumla yeni islem acilmaz.']


