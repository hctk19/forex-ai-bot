"""Repair real IG primary history before planning; no invented bars or proxy feeds."""
from dataclasses import replace
from datetime import datetime
import logging
from math import isfinite
from statistics import median

from .candle_health import SECONDS, series_health
from .commodity_store import CommodityCandleStore, IG_CANONICAL_SOURCES, aggregate_complete_candles
from .data_integrity import IG_COMMODITY_PRICE_SCALES, assess_price_family_coherence
from .models import Timeframe

LOG = logging.getLogger(__name__)


def repair_snapshot(provider, snapshot, now, attempts, group):
    ig = getattr(provider, 'ig', None)
    store = getattr(ig, 'candle_store', None)
    if not isinstance(store, CommodityCandleStore) or getattr(ig, 'configured', False) is not True:
        return snapshot, dict(status='PRIMARY_REPAIR_UNAVAILABLE')
    state = getattr(ig, '_scan_market_states', {}).get(snapshot.symbol, {})
    try:
        closed = (state.get('status') in {'CLOSED', 'EDITS_ONLY', 'ON_AUCTION', 'ON_AUCTION_NO_EDITS'}
                  and 0 <= (now-datetime.fromisoformat(state['checked_at'])).total_seconds() < 300)
    except (KeyError, ValueError, TypeError):
        closed = False
    if closed:
        return snapshot, dict(status='BROKER_CLOSED')
    updated = dict(snapshot.series)
    outcomes = {}
    repaired = []
    health_by_tf = {tf:series_health(updated.get(tf), snapshot.symbol, tf, now) for tf in SECONDS}
    # Spend the existing network budget first on stale execution prices, then H1 gaps.
    priority = (Timeframe.M5, Timeframe.H1, Timeframe.M15)
    timeframes = sorted(SECONDS, key=lambda tf:(
        0 if tf == Timeframe.M5 and not health_by_tf[tf].get('fresh')
        else 1 if tf == Timeframe.H1 else 2, priority.index(tf)))
    for tf in timeframes:
        original = updated.get(tf)
        health = health_by_tf[tf]
        if health['valid']:
            continue
        native = tuple(getattr(original, 'candles', ()))
        if not native:
            outcomes[tf.value] = 'NATIVE_HISTORY_REQUIRED'
            continue
        def source():
            m5 = tuple(store.completed_candles(snapshot.symbol, Timeframe.M5,
                        max(260, len(native)*12+12), sources=IG_CANONICAL_SOURCES))
            if tf == Timeframe.M5:
                return m5
            exact = aggregate_complete_candles(m5, Timeframe.M5, tf, now=now)
            rows = {b.timestamp:b for b in exact}
            if tf == Timeframe.H1:
                quarters = store.completed_candles(snapshot.symbol, Timeframe.M15,
                    max(32, len(native) * 4 + 4), sources=IG_CANONICAL_SOURCES)
                for hour in aggregate_complete_candles(quarters, Timeframe.M15, tf, now=now):
                    rows.setdefault(hour.timestamp, hour)
            rows.update((b.timestamp,b) for b in store.completed_candles(
                snapshot.symbol, tf, max(32,len(native)), sources=IG_CANONICAL_SOURCES))
            return tuple(rows[t] for t in sorted(rows))
        def join(rows):
            if not rows:
                return None
            rows = rows[-96:]
            by_stamp = {b.timestamp:b for b in native}
            ratios = [b.close/by_stamp[b.timestamp].close for b in rows
                      if b.timestamp in by_stamp and by_stamp[b.timestamp].close > 0]
            if not ratios:
                return None
            allowed = IG_COMMODITY_PRICE_SCALES.get(snapshot.symbol, (1.,))
            scale = min(allowed, key=lambda v:abs(median(ratios)*v-1))
            if any(not isfinite(r) or abs(r*scale-1) > .02 for r in ratios):
                return None
            by_stamp.update((b.timestamp,replace(b,open=b.open*scale,high=b.high*scale,
                            low=b.low*scale,close=b.close*scale)) for b in rows if b.timestamp not in by_stamp)
            bars = tuple(by_stamp[t] for t in sorted(by_stamp))[-max(32,len(native)):]
            candidate = replace(original,candles=bars,provider='ig_primary_history_repair',fetched_at=now)
            return candidate if series_health(candidate,snapshot.symbol,tf,now)['valid'] else None
        candidate = None
        # The in-process IG snapshot can be ahead of the persisted candle store.
        # Build M15 from exactly three verified closed M5 bars before using the API.
        m5_series = updated.get(Timeframe.M5)
        if tf == Timeframe.M15 and getattr(m5_series,'provider',None) in ('ig','ig_primary_history_repair'):
            candidate = join(aggregate_complete_candles(m5_series.candles, Timeframe.M5, tf, now=now))
        if candidate is None:
            candidate = join(source())
        network_key = 'primary_network:' + group
        fetch_key = ('primary_network_request',snapshot.symbol,'H1' if tf == Timeframe.H1 else 'M5')
        if candidate is None and attempts.get(network_key,0) < 2 and not attempts.get(fetch_key):
            method = getattr(ig, 'repair_hourly_tail' if tf == Timeframe.H1 else 'repair_intraday_gap', None)
            if callable(method):
                attempts[fetch_key] = True
                attempts[network_key] = attempts.get(network_key,0)+1
                try:
                    if tf == Timeframe.H1:
                        method(snapshot.symbol,limit=max(32,len(native)))
                    else:
                        method(snapshot.symbol,limit=max(260,len(native)),minimum_points=12)
                except Exception as exc:
                    LOG.warning('V3_PRIMARY_HISTORY_REQUEST_FAILED | symbol=%s | timeframe=%s | error_type=%s',
                                snapshot.symbol,tf.value,type(exc).__name__)
                candidate = join(source())
        if candidate is None:
            outcomes[tf.value] = health['reason']
            continue
        proposal = replace(snapshot,series={**updated,tf:candidate},fetched_at=now)
        if not assess_price_family_coherence(proposal).passed:
            outcomes[tf.value] = 'STRATEGY_PRICE_FAMILY_MISMATCH'
            continue
        updated[tf] = candidate
        repaired.append(tf.value)
        outcomes[tf.value] = 'REPAIRED_WITH_COMPLETED_IG_CANDLES'
    result = replace(snapshot,series=updated,fetched_at=now) if repaired else snapshot
    from .family_strategies import _validated
    _, error = _validated(result,now)
    status = 'REFRESHED' if error is None else 'PARTIALLY_REPAIRED' if repaired else 'PRIMARY_REPAIR_UNRESOLVED'
    report = dict(status=status,repaired_timeframes=repaired,timeframes=outcomes,
                  remaining_error=error,network_attempts=attempts.get('primary_network:'+group,0))
    LOG.info('V3_PRIMARY_HISTORY_REPAIR | symbol=%s | status=%s | repaired=%s | remaining=%s | network_attempts=%s',
             snapshot.symbol,status,','.join(repaired),error,report['network_attempts'])
    return result,report
