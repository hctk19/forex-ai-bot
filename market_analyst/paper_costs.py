"""Observed quote evidence for PAPER. Unknown execution costs never become verified."""
from datetime import UTC,datetime
from math import isfinite
from .models import Timeframe
from .family_strategies import atr

SCALES={'XAU/USD':(1.,),'XAG/USD':(1.,.01),'WTI':(1.,.01),
        'BRENT':(1.,.01),'NATGAS':(1.,.001)}

def normalize_quote(raw, snapshot, now):
    result=dict(symbol=snapshot.symbol,at=now.isoformat(),available=False,
                reason='QUOTE_UNAVAILABLE',costs_verified=False,
                commission_status='UNKNOWN',slippage_status='ASSUMED_NOT_MEASURED')
    if not isinstance(raw,dict):
        return result
    # A closed/edits-only authenticated market veto survives missing/stale prices.
    if raw.get('new_entry_allowed') is False:
        return dict(result,reason='QUOTE_MARKET_NOT_OPEN',entry_veto=True)
    stamp=raw.get('timestamp')
    if isinstance(stamp,str):
        try: stamp=datetime.fromisoformat(stamp.replace('Z','+00:00'))
        except ValueError: stamp=None
    if not isinstance(stamp,datetime) or stamp.utcoffset() is None:
        return dict(result,reason='QUOTE_TIMESTAMP_UNVERIFIED')
    age=(now-stamp).total_seconds()
    if not 0<=age<=30:
        return dict(result,reason='QUOTE_STALE_OR_FUTURE',quote_age_seconds=age)
    bid,ask=raw.get('bid'),raw.get('offer',raw.get('ask'))
    if not all(type(v) in (int,float) and isfinite(v) and v>0 for v in (bid,ask)) or ask<bid:
        return dict(result,reason='QUOTE_BID_ASK_INVALID')
    if raw.get('new_entry_allowed') is not True:
        return dict(result,reason='QUOTE_MARKET_NOT_OPEN',entry_veto=raw.get('new_entry_allowed') is False)
    bars=snapshot.get(Timeframe.M5).candles
    reference=bars[-1].close
    midpoint=(bid+ask)/2
    scales=SCALES.get(snapshot.symbol,(1.,))
    # IG currency quotes may use pip display units; only these documented
    # currency display factors and the authenticated batch source are eligible.
    if raw.get('provider')=='ig_market_batch' and '/' in snapshot.symbol and snapshot.symbol not in SCALES:
        scales=(1.,.01) if snapshot.symbol.endswith('/JPY') else (1.,.0001)
    scale=min(scales,key=lambda s:abs(midpoint*s-reference))
    # Restrict to known IG display-unit conversions; never infer arbitrary scaling.
    if abs(midpoint*scale-reference)/reference>.02:
        return dict(result,reason='QUOTE_PRICE_FAMILY_MISMATCH',
                    raw_bid=bid,raw_ask=ask,reference_close=reference,scale=scale,
                    price_ratio=midpoint*scale/reference,
                    reference_provider=snapshot.get(Timeframe.M5).provider)
    delay=raw.get('delay_status','UNKNOWN')
    if delay not in {'REALTIME','DELAYED','UNKNOWN'}:
        delay='UNKNOWN'
    if delay=='UNKNOWN' and raw.get('delayed_price') is False:
        delay='REALTIME'
    from .execution_costs import commission_schedule
    schedule=commission_schedule(raw,snapshot.symbol)
    bid,ask=bid*scale,ask*scale
    return dict(result,available=True,reason='OBSERVED_BID_ASK',
                bid=bid,ask=ask,spread=ask-bid,mid=(bid+ask)/2,
                quote_at=stamp.isoformat(),quote_age_seconds=age,
                provider=raw.get('provider','ig_price_stream'),scale=scale,
                delay_status=delay,timestamp_source=raw.get('timestamp_source','provider'),
                new_entry_allowed=True,spread_observed=True,
                delay_source=raw.get('delay_source','IG_PRICE_DELAY_FIELD'),
                timestamp_date_status=raw.get('timestamp_date_status','PROVIDER_TIMESTAMP'),
                commission_assumed_zero=schedule['commission_status']=='UNKNOWN',**schedule)

def capture_quote(provider,snapshot,now,*,allow_http=False,clock=None):
    raw=None
    ig=getattr(provider,'ig',None)
    stream=getattr(ig,'stream',None)
    if stream is not None and callable(getattr(stream,'paper_quote',None)):
        raw=stream.paper_quote(snapshot.symbol,now=now)
    result=normalize_quote(raw,snapshot,clock() if clock is not None else now)
    cache=getattr(ig,'_paper_quote_cache',None)
    if cache is not None and callable(getattr(cache,'quote',None)) and not result.get('entry_veto'):
        batch_raw=cache.quote(snapshot.symbol)
        batch=normalize_quote(batch_raw,snapshot,clock() if clock is not None else now)
        if batch.get('entry_veto') or (batch['available'] and (not result['available'] or result.get('delay_status')=='UNKNOWN')) or (not result['available'] and isinstance(batch_raw,dict)):
            result=batch
    if result['available'] or result.get('entry_veto') or not allow_http or not callable(getattr(ig,'execution_quality',None)):
        return result
    try:
        q=ig.execution_quality(snapshot,allow_http=True)
        if q.market_open is False:
            return dict(result,at=(clock() if clock is not None else now).isoformat(),
                        reason='QUOTE_MARKET_NOT_OPEN',entry_veto=True)
        raw=dict(bid=q.bid,ask=q.ask,timestamp=q.quote_timestamp,
                 provider=str(q.provider),new_entry_allowed=q.market_open if type(q.market_open) is bool else None,
                 delay_status='REALTIME' if q.delayed_price is False else 'DELAYED' if q.delayed_price is True else 'UNKNOWN')
        return normalize_quote(raw,snapshot,clock() if clock is not None else now)
    except Exception as exc:
        # Provider exceptions may contain credential URLs. Persist fixed metadata only.
        return dict(result,at=(clock() if clock is not None else now).isoformat(),reason='QUOTE_FETCH_FAILED',error_type=type(exc).__name__)

def apply_quote(candidate,evidence):
    """Use an observed PAPER quote only with explicit delay and fill assumptions."""
    from dataclasses import replace
    if not evidence.get('available') or evidence.get('delay_status')=='DELAYED':
        return candidate,dict(evidence,applied=False,fill_model='REFERENCE_ASSUMED')
    side=1 if candidate.side=='BUY' else -1
    fill=evidence['ask'] if side==1 else evidence['bid']
    if abs(fill-candidate.entry)>.5*candidate.atr:
        return candidate,dict(evidence,applied=False,reason='OBSERVED_ENTRY_MOVED_TOO_FAR',
                              fill_model='REFERENCE_ASSUMED',entry_veto=True)
    model='OBSERVED_SPREAD' if evidence['delay_status']=='REALTIME' else 'OBSERVED_SPREAD_DELAY_UNKNOWN'
    quote=dict(evidence,applied=True,fill_model=model,
               exit_price_model='MID_ADJUSTED_BY_ENTRY_HALF_SPREAD',
               exit_spread_status='ENTRY_SPREAD_HELD_CONSTANT_ASSUMPTION')
    return replace(candidate,entry=fill,bid=evidence['bid'],ask=evidence['ask'],
                   quote_age_seconds=evidence['quote_age_seconds'],cost_evidence=quote),quote

def costs_report(db):
    try:
        rows=db.execute('SELECT payload FROM v3_quote_evidence ORDER BY id DESC LIMIT 500').fetchall()
    except Exception:
        return ['MALIYET KAYDI HENUZ YOK; sifir maliyet anlamina gelmez.']
    latest={}
    import json
    for (raw,) in rows:
        row=json.loads(raw)
        latest.setdefault(row['symbol'],row)
    lines=['GOZLENEN FIYAT / MALIYET KANITI - broker dolumu degildir']
    for symbol,row in sorted(latest.items()):
        if row.get('available'):
            lines.append(f"{symbol}: bid={row['bid']} ask={row['ask']} spread={row['spread']} | kaynak={row['provider']} | UTC={row['quote_at']} | gecikme={row['delay_status']} | zaman={row.get('timestamp_source','UNKNOWN')} | tarih={row.get('timestamp_date_status','UNKNOWN')}")
        else:
            lines.append(f"{symbol}: {row.get('reason','UNAVAILABLE')} | UTC={row.get('at')}")
    from .execution_costs import receipt_report
    schedules={q.get('commission_status','UNKNOWN') for q in latest.values() if q.get('available')}
    lines.append('Komisyon siniflari: '+', '.join(sorted(schedules)))
    lines.append('PUBLIC_OTC_CFD_SCHEDULE_ZERO: standart IG OTC CFD tarifesi; hesaba tahsil edilmis ucret kaniti degildir.')
    lines.extend(receipt_report(db))
    lines.append('Gelecekteki kayma, cikis spreadi, finansman ve kur cevirme maliyeti tam dogrulanmadi. costs_verified=false.')
    lines.append('Gecikme UNKNOWN ise fiyat gercek zamanli diye sunulmaz. Kotasyon bulunamayan demo girisleri REFERENCE_ASSUMED olarak ayrilir.')
    return lines
