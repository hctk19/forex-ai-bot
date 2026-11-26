"""Versioned, closed-candle PAPER strategies independent of the legacy signal gate.

Thresholds are frozen hypotheses, not optimized or estimated win probabilities.
Targets are observed opposing structure; insufficient reward produces WAIT.
"""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from zoneinfo import ZoneInfo

from .assets import PROFILES
from .contextual_evidence import assess_session
from .data_integrity import assess_price_family_coherence
from .market_groups import group_for, group_policy
from .models import Timeframe

VERSION = 'family_v2'
DURATIONS = {Timeframe.M5: 300, Timeframe.M15: 900, Timeframe.H1: 3600}

@dataclass(frozen=True)
class Parameters:
    setup: str
    stop_floor: float
    stop_ceiling: float
    stop_buffer: float
    maximum_bar_atr: float
    maximum_extension_atr: float
    minimum_rr: float

PARAMETERS = {
    'forex': Parameters('FX_TREND_PULLBACK', .8, 2.5, .15, 1.8, 1.2, 1.6),
    'metals': Parameters('METAL_SWEEP_OR_RETEST', 1, 3, .2, 2, 1.1, 1.8),
    'energy': Parameters('ENERGY_BREAK_RETEST', 1.2, 3.5, .25, 1.8, 1.2, 1.8),
    'indices': Parameters('INDEX_OPENING_RANGE_RETEST', 1, 3, .2, 1.8, 1, 1.6),
}
# Cash-session clocks follow exchange timezone/DST; no fixed UTC offset.
INDEX_CLOCKS = {
    'NAS100': ('America/New_York', 9, 30), 'SPX500': ('America/New_York', 9, 30),
    'US30': ('America/New_York', 9, 30), 'GER40': ('Europe/Berlin', 9, 0),
    'FRA40': ('Europe/Paris', 9, 0), 'EU50': ('Europe/Berlin', 9, 0),
    'UK100': ('Europe/London', 8, 0), 'JPN225': ('Asia/Tokyo', 9, 0),
    'HK50': ('Asia/Hong_Kong', 9, 30), 'AUS200': ('Australia/Sydney', 10, 0),
}

def ema(values, period):
    value = values[0]
    alpha = 2 / (period + 1)
    for item in values[1:]:
        value += alpha * (item - value)
    return value

def atr(bars, period=14):
    return sum(max(b.high-b.low, abs(b.high-a.close), abs(b.low-a.close))
               for a, b in zip(bars[-period-1:-1], bars[-period:])) / period

def efficiency(bars):
    closes = [b.close for b in bars[-21:]]
    travel = sum(abs(b-a) for a, b in zip(closes, closes[1:]))
    return abs(closes[-1]-closes[0]) / travel if travel else 0

def trend(bars):
    closes = [b.close for b in bars]
    fast, slow = ema(closes, 8), ema(closes, 21)
    slope = fast - ema(closes[:-3], 8)
    return 1 if closes[-1] > fast > slow and slope > 0 else (
        -1 if closes[-1] < fast < slow and slope < 0 else 0)

def _failure(symbol, group, reason, evidence=None):
    return dict(symbol=symbol, group=group, strategy_id=VERSION+'_'+group,
                accepted=False, side='WAIT', reason=reason, evidence=evidence or {})

def _validated(snapshot, now):
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return None, 'STRATEGY_CLOCK_UNVERIFIED'
    if snapshot is None or getattr(snapshot, 'symbol', None) not in PROFILES:
        return None, 'STRATEGY_SYMBOL_UNAVAILABLE'
    histories = {}
    for tf, seconds in DURATIONS.items():
        series = snapshot.series.get(tf)
        bars = list(getattr(series, 'candles', ()))[-96:]
        if len(bars) < 32:
            return None, 'STRATEGY_HISTORY_INSUFFICIENT_'+tf.value
        if getattr(series, 'symbol', None) != snapshot.symbol or getattr(series, 'timeframe', None) != tf:
            return None, 'STRATEGY_SERIES_IDENTITY_MISMATCH'
        stamps = []
        for bar in bars:
            if bar.timestamp.utcoffset() is None:
                return None, 'STRATEGY_TIMESTAMP_UNVERIFIED'
            if bar.timestamp + timedelta(seconds=seconds) > now:
                return None, 'STRATEGY_INCOMPLETE_CANDLE'
            values = (bar.open, bar.high, bar.low, bar.close)
            if not all(type(v) in (float, int) and isfinite(v) and v > 0 for v in values):
                return None, 'STRATEGY_INVALID_OHLC'
            if bar.high < max(bar.open, bar.close, bar.low) or bar.low > min(bar.open, bar.close, bar.high):
                return None, 'STRATEGY_INVALID_OHLC'
            stamps.append(bar.timestamp)
        if stamps != sorted(set(stamps)):
            return None, 'STRATEGY_NON_MONOTONIC_HISTORY'
        age = (now-bars[-1].timestamp).total_seconds()-seconds
        if not 0 <= age <= seconds:
            return None, 'STRATEGY_STALE_'+tf.value
        tail = bars[-6:] if tf == Timeframe.M5 else bars[-3:]
        if any((b.timestamp-a.timestamp).total_seconds() != seconds for a,b in zip(tail,tail[1:])):
            return None, 'STRATEGY_RECENT_DATA_GAP_'+tf.value
        histories[tf] = bars
    family = assess_price_family_coherence(snapshot)
    if not family.passed:
        return None, 'STRATEGY_PRICE_FAMILY_MISMATCH'
    return histories, None

def opposing_targets(histories, side, entry):
    """Nearest confirmed pivot or historical extreme; never skip a nearer wall."""
    levels = set()
    for tf in (Timeframe.M15, Timeframe.H1):
        bars = histories[tf][-64:]
        for index in range(2, len(bars)-2):
            window = bars[index-2:index+3]
            bar = bars[index]
            level = bar.high if side == 1 else bar.low
            if level == (max(b.high for b in window) if side == 1 else min(b.low for b in window)):
                levels.add(level)
        levels.add(max(b.high for b in bars) if side == 1 else min(b.low for b in bars))
    return sorted((x for x in levels if side*(x-entry) > 0), reverse=side == -1)

def opening_range_window(symbol, now):
    """Keep an expired strategy window distinct from missing candle evidence."""
    zone, hour, minute = INDEX_CLOCKS[symbol]
    local = now.astimezone(ZoneInfo(zone))
    start = local.replace(hour=hour, minute=minute, second=0, microsecond=0).astimezone(UTC)
    elapsed = (now-start).total_seconds()
    status = ("NON_TRADING_DAY" if local.weekday() >= 5 else
              "BEFORE_ENTRY_WINDOW" if elapsed < 1800 else
              "ENTRY_WINDOW_ENDED" if elapsed > 12600 else "ACTIVE")
    return dict(status=status, active=status == "ACTIVE", session_start=start.isoformat(),
                timezone=zone, elapsed_seconds=elapsed)


def opening_range(symbol, bars, now):
    window = opening_range_window(symbol, now)
    if not window["active"]:
        return None
    zone = window["timezone"]
    start = datetime.fromisoformat(window["session_start"])
    opening = [b for b in bars if start <= b.timestamp < start+timedelta(minutes=30)]
    expected = [start+timedelta(minutes=5*i) for i in range(6)]
    if [b.timestamp for b in opening] != expected:
        return None
    return dict(high=max(b.high for b in opening), low=min(b.low for b in opening),
                session_start=start.isoformat(), timezone=zone)

def weekly_pause(now):
    """Weekly strategy pause anchored at 17:00 New York, including DST."""
    local=now.astimezone(ZoneInfo('America/New_York'))
    return (local.weekday()==5 or (local.weekday()==6 and local.hour<17)
            or (local.weekday()==4 and local.hour>=17))

def propose(snapshot, *, now):
    symbol = getattr(snapshot, 'symbol', 'UNKNOWN')
    group = group_for(symbol)
    if group not in PARAMETERS:
        return _failure(symbol, group, 'STRATEGY_GROUP_UNSUPPORTED')
    histories, error = _validated(snapshot, now)
    if error:
        return _failure(symbol, group, error)
    utc = now.astimezone(UTC)
    if weekly_pause(utc):
        return _failure(symbol, group, 'STRATEGY_MARKET_WEEKEND')
    if group != 'indices' and not assess_session(PROFILES[symbol], utc).relevant:
        return _failure(symbol, group, 'STRATEGY_INACTIVE_SESSION')
    m5, m15, h1 = (histories[tf] for tf in DURATIONS)
    volatility = atr(m5)
    if not isfinite(volatility) or volatility <= 0:
        return _failure(symbol, group, 'STRATEGY_ZERO_VOLATILITY')
    p = PARAMETERS[group]
    # Natural gas has a stricter expansion guard and a wider volatility floor.
    if symbol == 'NATGAS':
        p = Parameters(p.setup, 1.5, p.stop_ceiling, .3, 1.6, 1, p.minimum_rr)
    previous, last = m5[-2:]
    span = last.high-last.low
    body = abs(last.close-last.open)/span if span else 0
    extension = abs(last.close-previous.close)/volatility
    evidence = dict(setup=p.setup, reference_candle_at=last.timestamp.isoformat(),
                    atr=volatility, body_ratio=body, extension_atr=extension,
                    h1_efficiency=efficiency(h1), h1_trend=trend(h1), m15_trend=trend(m15),
                    costs_verified=False)
    evidence['checks']=dict(bar_size=span/volatility <= p.maximum_bar_atr,
                            extension=extension <= p.maximum_extension_atr)
    if span/volatility > p.maximum_bar_atr or extension > p.maximum_extension_atr:
        return _failure(symbol, group, 'STRATEGY_EXPANSION_OR_CHASE', evidence)
    side = trend(h1)
    aligned = side != 0 and trend(m15) == side
    accepted = False
    setup = p.setup
    if group == 'forex':
        level = ema([b.close for b in m5[:-1]], 8)
        touched = (min(b.low for b in m5[-4:-1]) <= level+.15*volatility if side == 1
                   else max(b.high for b in m5[-4:-1]) >= level-.15*volatility)
        trigger = last.close > previous.high if side == 1 else last.close < previous.low
        accepted = aligned and efficiency(h1) >= .25 and touched and trigger
        evidence.update(pullback_ema=level, pullback_touched=touched)
        evidence['checks'].update(h1_direction=side!=0,mtf_alignment=aligned,
            h1_efficiency=efficiency(h1)>=.25,pullback_touch=touched,trigger_break=trigger)
    elif group == 'metals':
        high = max(b.high for b in m5[-9:-1])
        low = min(b.low for b in m5[-9:-1])
        range_mode = efficiency(h1) < .25
        if range_mode:
            range_low, range_high = min(b.low for b in m15[-20:-1]), max(b.high for b in m15[-20:-1])
            width = range_high-range_low
            if width > 0:
                position = (last.close-range_low)/width
                side = 1 if position <= .2 else -1 if position >= .8 else 0
            else:
                side = 0
            setup = 'METAL_RANGE_SWEEP'
        sweep = ((last.low < low-.05*volatility and last.close > low) if side == 1
                 else (last.high > high+.05*volatility and last.close < high))
        old = m5[-10:-2]
        breakout_level = max(b.high for b in old) if side == 1 else min(b.low for b in old)
        retest = (side*(previous.close-breakout_level)>0 and
                  (last.low <= breakout_level+.15*volatility if side==1 else last.high>=breakout_level-.15*volatility)
                  and side*(last.close-breakout_level)>0)
        accepted = side != 0 and (range_mode and sweep or aligned and (sweep or retest))
        evidence.update(swept_high=high, swept_low=low, sweep=sweep, retest=retest, range_mode=range_mode)
        evidence['checks'].update(direction=side!=0,
            regime_confirmation=(range_mode and sweep or aligned and (sweep or retest)))
    elif group == 'energy':
        old = m5[-14:-2]
        level = max(b.high for b in old) if side == 1 else min(b.low for b in old)
        retest = last.low <= level+.15*volatility if side == 1 else last.high >= level-.15*volatility
        accepted = aligned and efficiency(h1)>=.3 and side*(previous.close-level)>0 and retest and side*(last.close-level)>0
        evidence.update(breakout_level=level, retest=retest)
        evidence['checks'].update(h1_direction=side!=0,mtf_alignment=aligned,
            h1_efficiency=efficiency(h1)>=.3,breakout_close=side*(previous.close-level)>0,
            retest=retest,hold_level=side*(last.close-level)>0)
    else:
        opening = opening_range(symbol, m5, utc)
        zone,hour,minute=INDEX_CLOCKS[symbol]
        local=utc.astimezone(ZoneInfo(zone))
        start=local.replace(hour=hour,minute=minute,second=0,microsecond=0).astimezone(UTC)
        in_window=local.weekday()<5 and 1800 <= (utc-start).total_seconds() <= 12600
        evidence['checks'].update(index_session_window=in_window,
            opening_range_data=opening is not None if in_window else None)
        if opening is None:
            return _failure(symbol, group, 'STRATEGY_OPENING_RANGE_UNAVAILABLE', evidence)
        level = opening['high'] if side == 1 else opening['low']
        retest = last.low <= level+.15*volatility if side == 1 else last.high >= level-.15*volatility
        accepted = aligned and side*(previous.close-level)>0 and retest and side*(last.close-level)>0
        evidence.update(opening_range=opening, retest=retest)
        evidence['checks'].update(h1_direction=side!=0,mtf_alignment=aligned,
            breakout_close=side*(previous.close-level)>0,retest=retest,
            hold_level=side*(last.close-level)>0)
    evidence['setup'] = setup
    evidence['checks'].update(candle_direction=side*(last.close-last.open)>0,
                             candle_body=body>=.45)
    if not accepted or side*(last.close-last.open)<=0 or body<.45:
        return _failure(symbol, group, 'STRATEGY_SETUP_NOT_CONFIRMED', evidence)
    entry = last.close
    structural_stop = (min(b.low for b in m5[-5:])-p.stop_buffer*volatility if side==1
                       else max(b.high for b in m5[-5:])+p.stop_buffer*volatility)
    distance = max(abs(entry-structural_stop), p.stop_floor*volatility)
    if distance/volatility > p.stop_ceiling:
        return _failure(symbol, group, 'STRATEGY_STOP_TOO_WIDE', evidence)
    stop = entry-side*distance
    targets = opposing_targets(histories, side, entry)
    if not targets or stop <= 0:
        return _failure(symbol, group, 'STRATEGY_TARGET_STRUCTURE_UNAVAILABLE', evidence)
    # Same assumptions as reference_demo: half-spread .02 ATR + friction .02 ATR.
    executable = entry+side*.02*volatility
    risk = abs(executable-stop)+.02*volatility
    reward = side*(targets[0]-executable)-.02*volatility
    minimum = max(p.minimum_rr, group_policy(symbol)['minimum_rr'])
    rr = reward/risk
    evidence.update(stop_atr=distance/volatility, net_rr=rr, minimum_rr=minimum,
                    target_source='NEAREST_CONFIRMED_M15_H1_PIVOT_OR_EXTREME',
                    h1_trend=trend(h1), m15_trend=trend(m15))
    if rr < minimum:
        return _failure(symbol, group, 'STRATEGY_NET_RR_BELOW_THRESHOLD', evidence)
    score = min(85, 64+int(body*8)+int(efficiency(h1)*10))
    return dict(symbol=symbol, group=group, strategy_id=VERSION+'_'+group, accepted=True,
                side='BUY' if side==1 else 'SELL', reason=setup, entry=entry, stop=stop,
                target=targets[0], target2=targets[1] if len(targets)>1 else None,
                atr=volatility, confidence=score, regime='mean_reversion' if setup=='METAL_RANGE_SWEEP' else 'strong_trend',
                trend='bullish' if side==1 else 'bearish', evidence=evidence)

