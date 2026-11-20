"""Frozen family-specific entry hypotheses for a separate forward PAPER lane."""
from math import isfinite
from ..market_groups import group_for
from ..models import Timeframe

def capture_entry_context(snapshot):
    context={}
    for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1):
        series=snapshot.series.get(tf)
        bars=getattr(series,'candles',())
        context[tf.value]=[dict(at=b.timestamp.isoformat(),open=b.open,high=b.high,
                               low=b.low,close=b.close) for b in bars[-3:] if all(hasattr(b,key) for key in ('timestamp','open','high','low','close'))]
    return context

def family_entry(candidate):
    group=group_for(candidate.symbol)
    result=dict(group=group,policy='family_confirmation_v1',accepted=False,
                reason='ENTRY_EVIDENCE_UNAVAILABLE')
    bars=candidate.entry_context.get('5m',())
    if len(bars)<2 or candidate.side not in {'BUY','SELL'}:
        return result
    previous,last=bars[-2:]
    values=[last.get(k) for k in ('open','high','low','close')]+[previous.get(k) for k in ('open','high','low','close')]
    if not all(isinstance(v,(float,int)) and isfinite(v) and v>0 for v in values) or candidate.atr<=0:
        return result
    if last['high']<max(last['open'],last['close']) or last['low']>min(last['open'],last['close']):
        return result
    side=1 if candidate.side=='BUY' else -1
    span=last['high']-last['low']
    body=abs(last['close']-last['open'])/span if span>0 else 0
    breakout=last['close']>previous['high'] if side==1 else last['close']<previous['low']
    directional=side*(last['close']-last['open'])>0
    extension=abs(last['close']-previous['close'])/candidate.atr
    if not breakout or not directional:
        return dict(result,reason='CLOSED_BREAKOUT_NOT_CONFIRMED')
    if group=='forex':
        retest=last['low']<=previous['close']+.1*candidate.atr if side==1 else last['high']>=previous['close']-.1*candidate.atr
        accepted=breakout and retest and directional and extension<=1
        reason='FX_RETEST_AND_CLOSED_BREAKOUT'
    elif group=='metals':
        rejection=(last['high']-last['close'])/span if side==1 and span else (last['close']-last['low'])/span if span else 1
        accepted=breakout and directional and body>=.55 and rejection<=.25 and extension<=.8
        reason='METAL_BODY_WICK_AND_EXTENSION'
    elif group=='energy':
        accepted=breakout and directional and side*(previous['close']-previous['open'])>0 and body>=.5 and span/candidate.atr<=1.5
        reason='ENERGY_TWO_CLOSED_BARS'
    elif group=='indices':
        m15=candidate.entry_context.get('15m',())
        accepted=bool(len(m15)>=2 and breakout and directional and extension<=1
                      and side*(m15[-1]['close']-m15[-2]['close'])>0)
        reason='INDEX_M15_AND_M5_BREAKOUT'
    else:
        return result
    return dict(result,accepted=bool(accepted),reason=reason,body_ratio=body,extension_atr=extension)
