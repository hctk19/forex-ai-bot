"""Bounded same-feed alternative when Yahoo's native M5 endpoint stalls."""
from datetime import UTC, datetime, timedelta
import logging
import os
import json

from .commodity_store import CommodityCandleStore, IG_CANONICAL_SOURCES, aggregate_complete_candles
from .forex_history import recent_valid
from .market_groups import group_for
from .models import Candle, Timeframe
from .yfinance_provider import REQUIRED_HISTORY, _select_ticker_frame as select_ticker, _is_yahoo_rate_limit_error

LOG=logging.getLogger(__name__)


def exact_m5(minutes,now):
    buckets={}
    for b in minutes:
        stamp=b.timestamp
        if stamp.utcoffset() is None or stamp.second or stamp.microsecond:
            continue
        stamp=stamp.astimezone(UTC)
        if stamp+timedelta(minutes=1)>now:
            continue
        boundary=stamp.replace(minute=stamp.minute-stamp.minute%5)
        buckets.setdefault(boundary,{})[stamp]=b
    result=[]
    for boundary,rows in sorted(buckets.items()):
        expected=[boundary+timedelta(minutes=i) for i in range(5)]
        if boundary+timedelta(minutes=5)>now or any(t not in rows for t in expected):
            continue
        bars=[rows[t] for t in expected]
        result.append(Candle(boundary,bars[0].open,max(b.high for b in bars),
                             min(b.low for b in bars),bars[-1].close))
    return tuple(result)


def coherent_join(native,derived,seconds,now):
    native=tuple(native);derived=tuple(derived)
    if len(native)<32 or not recent_valid(derived,seconds,now):
        return ()
    old={b.timestamp:b for b in native}
    overlaps=[b for b in derived if b.timestamp in old][-6:]
    # Same Yahoo instrument/feed: do not infer a scale or accept a new family.
    if not overlaps or any(abs(b.close/old[b.timestamp].close-1)>.002 for b in overlaps):
        return ()
    old.update((b.timestamp,b) for b in derived)
    return tuple(old[t] for t in sorted(old))[-len(native):]


def repair_cached_sources(yf,symbols,*,now,ig=None):
    # Only the concrete SDK adapter has this contract. Test/legacy adapters
    # without a normalizer do not acquire extra network responsibilities.
    required=('_normalize_frame','_download_batch','_write_cache','cached_candles','yahoo_symbol')
    if not all(callable(getattr(type(yf),name,None)) for name in required):
        return
    native={}
    for symbol in sorted(set(symbols)):
        if group_for(symbol) not in {'forex', 'metals', 'energy', 'indices'}:continue
        bars=yf.cached_candles(symbol,Timeframe.M5,REQUIRED_HISTORY[Timeframe.M5],allow_stale=True)
        if not bars or recent_valid(bars,300,now):continue
        store=getattr(ig,'candle_store',None)
        if isinstance(store,CommodityCandleStore):
            existing=store.completed_candles(symbol,Timeframe.M5,6,sources=IG_CANONICAL_SOURCES)
            if recent_valid(existing,300,now):continue
        native[symbol]=tuple(bars)
    # Write exclusively to Yahoo's native analysis cache. IG history and execution quotes stay independent.
    candidates=list(native)
    if not candidates:return
    # At most four ordinary six-symbol batches, rotating unresolved assets.
    offset=(int(now.timestamp())//300*6)%len(candidates)
    candidates=(candidates[offset:]+candidates[:offset])[:24]
    size=min(6,max(1,int(os.getenv('YFINANCE_BATCH_SIZE','6'))))
    for start in range(0,len(candidates),size):
        symbols=candidates[start:start+size]
        permitted=getattr(yf,'_network_permitted',None)
        if callable(permitted) and not permitted(symbols[0],Timeframe.M5):return
        try:
            # _download_batch enforces the exact same local daily/minute/scan
            # reservation and serialized Yahoo SDK lock as ordinary downloads.
            metrics=getattr(yf,'_metrics',None)
            if isinstance(metrics,dict):
                metrics['downloads']=metrics.get('downloads',0)+1
                metrics['batches']=metrics.get('batches',0)+1
                metrics['max_batch_tickers']=max(metrics.get('max_batch_tickers',0),len(symbols))
            frame=yf._download_batch(tuple(yf.yahoo_symbol(s) for s in symbols),'1m','5d')
        except Exception as exc:
            if _is_yahoo_rate_limit_error(exc) and callable(getattr(yf,'_open_rate_limit_circuit',None)):
                yf._open_rate_limit_circuit()
            LOG.info('YF_MINUTE_REPAIR_BATCH | result=UNAVAILABLE | symbols=%s | error_type=%s',
                     len(symbols),type(exc).__name__)
            return
        failures=getattr(yf,'_last_batch_failures',{})
        if any(_is_yahoo_rate_limit_error(reason) for reason in failures.values()):
            if callable(getattr(yf,'_open_rate_limit_circuit',None)):yf._open_rate_limit_circuit()
            return
        for symbol in symbols:
            try:
                selected=select_ticker(frame,yf.yahoo_symbol(symbol),len(symbols))
                minutes=yf._normalize_frame(symbol,Timeframe.M5,selected,
                    required_rows=(len(native[symbol])+12)*5,source_seconds=60)
                m5=exact_m5(minutes,now)
                joined=coherent_join(native[symbol],m5,300,now)
                if not joined:
                    old={b.timestamp:b for b in native[symbol]}
                    overlap=[b for b in m5 if b.timestamp in old][-6:]
                    evidence=dict(source_recent_valid=recent_valid(m5,300,now),
                        source_tail=[b.timestamp.isoformat() for b in m5[-6:]],
                        overlap_bars=len(overlap),
                        maximum_overlap_error=max((abs(b.close/old[b.timestamp].close-1) for b in overlap),default=None),
                        native_latest=native[symbol][-1].timestamp.isoformat(),clock=now.isoformat())
                    LOG.info('YF_MINUTE_REPAIR | symbol=%s | result=NOT_FRESH_OR_COHERENT | source_latest=%s | evidence=%s',
                             symbol,m5[-1].timestamp.isoformat() if m5 else None,json.dumps(evidence,allow_nan=False))
                    continue
                yf._write_cache(symbol,Timeframe.M5,len(joined),joined)
                success=getattr(yf,'_mark_scan_success',None)
                if callable(success):success(symbol,Timeframe.M5,len(joined))
                repaired=['5m']
                for tf,seconds in ((Timeframe.M15,900),(Timeframe.H1,3600)):
                    old=yf.cached_candles(symbol,tf,REQUIRED_HISTORY[tf],allow_stale=True)
                    if not old or recent_valid(old,seconds,now):continue
                    derived=aggregate_complete_candles(m5,Timeframe.M5,tf,now=now)
                    result=coherent_join(old,derived,seconds,now)
                    if result:
                        yf._write_cache(symbol,tf,len(result),result)
                        if callable(success):success(symbol,tf,len(result))
                        repaired.append(tf.value)
                LOG.info('YF_MINUTE_REPAIR | symbol=%s | result=REPAIRED | timeframes=%s | latest=%s | source_interval=1m | exact_buckets=true',
                         symbol,','.join(repaired),joined[-1].timestamp.isoformat())
            except Exception as exc:
                LOG.info('YF_MINUTE_REPAIR | symbol=%s | result=UNAVAILABLE | error_type=%s',symbol,type(exc).__name__)
