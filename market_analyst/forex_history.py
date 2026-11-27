"""Bounded IG closed-bar repair for incomplete Yahoo FX intraday series.

No timestamps or missing bars are invented. Only documented FX display scales
are normalized; old Yahoo bars remain a disclosed indicator-history backfill.
"""
from datetime import UTC,datetime,timedelta
from dataclasses import replace
from statistics import median
from math import isfinite
import logging,os
from .models import Timeframe
from .commodity_store import CommodityCandleStore,IG_CANONICAL_SOURCES,aggregate_complete_candles
from .market_groups import group_for

LOG=logging.getLogger(__name__)
SECONDS={Timeframe.M5:300,Timeframe.M15:900,Timeframe.H1:3600}

def recent_valid(bars,seconds,now):
    n=6 if seconds==300 else 3
    if len(bars)<n:return False
    tail=bars[-n:]
    if any(b.timestamp.utcoffset() is None or b.timestamp+timedelta(seconds=seconds)>now for b in tail):return False
    age=(now-tail[-1].timestamp).total_seconds()-seconds
    return 0<=age<=seconds and all((b.timestamp-a.timestamp).total_seconds()==seconds for a,b in zip(tail,tail[1:]))

def repair(router,symbol,timeframe,native,limit,*,now=None):
    native=tuple(native)
    if (os.getenv('V3_INSTRUMENT_STRATEGIES_ENABLED','false').lower()!='true'
            or group_for(symbol)!='forex' or timeframe not in SECONDS or not native):return native,False
    now=now or datetime.now(UTC);seconds=SECONDS[timeframe]
    if recent_valid(native,seconds,now):return native,False
    ig=router.ig;store=getattr(ig,'candle_store',None)
    if not isinstance(store,CommodityCandleStore) or not getattr(ig,'configured',False):return native,False
    def read_source():
        m5=tuple(store.completed_candles(symbol,Timeframe.M5,limit*12+12,sources=IG_CANONICAL_SOURCES))
        if timeframe!=Timeframe.H1:return m5
        hourly=tuple(store.completed_candles(symbol,Timeframe.H1,limit,sources=IG_CANONICAL_SOURCES))
        if recent_valid(hourly,3600,now):return hourly
        return tuple(aggregate_complete_candles(m5,Timeframe.M5,Timeframe.H1,now=now))
    source=read_source()
    # At most eight bootstrap/repair HTTP calls per complete 48-symbol scan.
    # A symbol is fetched once per M5 boundary, shared by all three timeframes.
    expected=datetime.fromtimestamp((int(now.timestamp())//300-1)*300,tz=UTC)
    attempts=getattr(router,'_forex_repair_boundaries',None)
    if not isinstance(attempts,dict):attempts={};router._forex_repair_boundaries=attempts
    used=getattr(router,'_forex_repairs_this_scan',0)
    wanted=(source if timeframe in {Timeframe.M5,Timeframe.H1} else
            tuple(aggregate_complete_candles(source,Timeframe.M5,timeframe,now=now)))
    if not recent_valid(wanted,seconds,now) and attempts.get((symbol,'1h' if timeframe==Timeframe.H1 else '5m'))!=expected and used<8:
        attempts[(symbol,'1h' if timeframe==Timeframe.H1 else '5m')]=expected;router._forex_repairs_this_scan=used+1
        try:
            if timeframe==Timeframe.H1:
                method=getattr(ig,'repair_hourly_tail',None)
                if callable(method):method(symbol,limit=60)
            else:ig.repair_intraday_gap(symbol,limit=60,minimum_points=12 if timeframe==Timeframe.M15 else 6)
        except Exception as exc:
            LOG.warning('V3_FX_HISTORY_REPAIR_FAILED | symbol=%s | error_type=%s',symbol,type(exc).__name__)
        source=read_source()
    recent=(source if timeframe in {Timeframe.M5,Timeframe.H1} else
            tuple(aggregate_complete_candles(source,Timeframe.M5,timeframe,now=now)))
    if not recent_valid(recent,seconds,now):
        LOG.info('V3_FX_HISTORY_REPAIR | symbol=%s | timeframe=%s | result=WAIT | reason=CURRENT_CONTIGUOUS_IG_BARS_REQUIRED | m5_rows=%s | budget_used=%s',
                 symbol,timeframe.value,len(source),getattr(router,'_forex_repairs_this_scan',0))
        return native,False
    by_stamp={b.timestamp:b for b in native}
    ratios=[b.close/by_stamp[b.timestamp].close for b in recent if b.timestamp in by_stamp and by_stamp[b.timestamp].close>0]
    allowed=(1.,.01) if symbol.endswith('/JPY') else (1.,.0001)
    if ratios:
        raw_ratio=median(ratios)
    else:
        older=[b for b in native if b.timestamp<recent[0].timestamp]
        if not older or (recent[0].timestamp-older[-1].timestamp).total_seconds()>seconds*2:return native,False
        raw_ratio=recent[0].open/older[-1].close
    scale=min(allowed,key=lambda v:abs(raw_ratio*v-1))
    if (not isfinite(raw_ratio) or abs(raw_ratio*scale-1)>.02
            or any(not isfinite(r) or abs(r*scale-1)>.02 for r in ratios)):
        LOG.warning('V3_FX_HISTORY_REPAIR | symbol=%s | timeframe=%s | result=BLOCKED | reason=PRICE_FAMILY_MISMATCH',symbol,timeframe.value)
        return native,False
    normalized=tuple(replace(b,open=b.open*scale,high=b.high*scale,low=b.low*scale,close=b.close*scale) for b in recent)
    joined=tuple([b for b in native if b.timestamp<normalized[0].timestamp]+list(normalized))[-limit:]
    if len(joined)<min(limit,200):return native,False
    LOG.info('V3_FX_HISTORY_REPAIR | symbol=%s | timeframe=%s | result=SUCCESS | latest=%s | ig_rows=%s | yahoo_backfill=true | display_scale=%s',
             symbol,timeframe.value,joined[-1].timestamp.isoformat(),len(normalized),scale)
    return joined,True




def complete_yahoo_hourly(symbol,native,m5,now):
    """Recover a delayed Yahoo H1 tail using exact same-feed completed M5 groups."""
    native=tuple(native);m5=tuple(m5)
    if group_for(symbol)!='forex' or len(native)<32 or recent_valid(native,3600,now):
        return native,False
    hourly=tuple(aggregate_complete_candles(m5,Timeframe.M5,Timeframe.H1,now=now))
    if not recent_valid(hourly,3600,now):return native,False
    by_stamp={b.timestamp:b for b in native}
    overlap=[(b,by_stamp[b.timestamp]) for b in hourly if b.timestamp in by_stamp]
    # Same source needs neither a guessed price scale nor a cross-feed splice.
    if not overlap or any(not isfinite(a.close/b.close) or abs(a.close/b.close-1)>.002
                          for a,b in overlap if b.close>0):return native,False
    if any(b.close<=0 for a,b in overlap):return native,False
    joined=tuple([b for b in native if b.timestamp<hourly[0].timestamp]+list(hourly))[-len(native):]
    if len(joined)<len(native) or not recent_valid(joined,3600,now):return native,False
    return joined,True
