"""The same primary-candle integrity checks for planning, repair and coverage."""
from datetime import datetime, timedelta
from math import isfinite

from .models import Timeframe

SECONDS = {Timeframe.M5: 300, Timeframe.M15: 900, Timeframe.H1: 3600}


def series_health(series, symbol, timeframe, now, *, collect_closed_stamps=False):
    seconds = SECONDS[timeframe]
    bars = tuple(getattr(series, 'candles', ()))[-96:]
    result = dict(available=bool(bars), fresh=False, valid=False,
                  contiguous=False, history_sufficient=len(bars) >= 32,
                  checked_bars=len(bars), recent_gaps=[])
    def fail(code):
        result['reason'] = code
        return result
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return fail('STRATEGY_CLOCK_UNVERIFIED')
    if not bars:
        return fail('STRATEGY_HISTORY_INSUFFICIENT_' + timeframe.value)
    result['provider'] = str(getattr(series, 'provider', 'unknown'))[:80]
    stamp = bars[-1].timestamp
    result['candle_at'] = stamp.isoformat()
    if stamp.utcoffset() is not None:
        age = (now - stamp).total_seconds() - seconds
        result.update(close_age_seconds=age, fresh=0 <= age <= seconds)
    calendar=None
    if timeframe==Timeframe.H1 and stamp.utcoffset() is not None:
        from .broker_h1_calendar import policy,expected_hour
        calendar=policy(symbol,series,now)
        if calendar:
            expected=expected_hour(symbol,now)
            result.update(session_calendar=calendar,expected_completed_hour=expected.isoformat() if expected else None,
                          freshness_basis='LAST_TRADABLE_COMPLETED_HOUR')
            result['fresh']=stamp==expected
    if len(bars) < 32:
        return fail('STRATEGY_HISTORY_INSUFFICIENT_' + timeframe.value)
    if getattr(series, 'symbol', None) != symbol or getattr(series, 'timeframe', None) != timeframe:
        return fail('STRATEGY_SERIES_IDENTITY_MISMATCH')
    stamps = []
    for bar in bars:
        if bar.timestamp.utcoffset() is None:
            return fail('STRATEGY_TIMESTAMP_UNVERIFIED')
        if bar.timestamp + timedelta(seconds=seconds) > now:
            return fail('STRATEGY_INCOMPLETE_CANDLE')
        values = (bar.open, bar.high, bar.low, bar.close)
        if not all(type(v) in (float, int) and isfinite(v) and v > 0 for v in values):
            return fail('STRATEGY_INVALID_OHLC')
        if bar.high < max(bar.open, bar.close, bar.low) or bar.low > min(bar.open, bar.close, bar.high):
            return fail('STRATEGY_INVALID_OHLC')
        stamps.append(bar.timestamp)
    if stamps != sorted(set(stamps)):
        return fail('STRATEGY_NON_MONOTONIC_HISTORY')
    if collect_closed_stamps:
        result["continuity_closed_stamps"] = [ts.isoformat() for ts in stamps[-24:]]
    if not result['fresh']:
        return fail('STRATEGY_STALE_' + timeframe.value)
    tail = bars[-6:] if timeframe == Timeframe.M5 else bars[-3:]
    for before, after in zip(tail, tail[1:]):
        delta = (after.timestamp - before.timestamp).total_seconds()
        if delta != seconds:
            if calendar and delta>seconds and delta%seconds==0:
                from .broker_h1_calendar import closed_gap
                if closed_gap(symbol,before.timestamp,after.timestamp):
                    result.setdefault('scheduled_closed_gaps',[]).append(dict(
                        after=before.timestamp.isoformat(),before=after.timestamp.isoformat(),
                        closed_hours=int(delta//seconds)-1))
                    continue
            result['recent_gaps'].append(dict(after=before.timestamp.isoformat(),
                before=after.timestamp.isoformat(), missing_bars=max(0, int(delta // seconds)-1)))
    if result['recent_gaps']:
        return fail('STRATEGY_RECENT_DATA_GAP_' + timeframe.value)
    result.update(valid=True, contiguous=True, reason='CURRENT_TRADING_SESSION_HISTORY' if calendar else 'CURRENT_CONTIGUOUS_COMPLETED_HISTORY')
    return result
