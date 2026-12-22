"""One frozen entry event per instrument, independent of the window experiment."""
from datetime import datetime, timedelta
from math import isfinite

from .family_strategies import atr, ema, trend, opening_range, opening_range_window
from .models import Timeframe
from .phase3_entry import finish, wait
from .structure_entry import PARAMETERS


def rule(profile):
    s = profile.symbol
    if profile.group == "forex":
        return "YEN_MOMENTUM" if s.endswith("/JPY") else "EMA_RECLAIM"
    if profile.group == "indices":
        return "OPENING_BREAK"
    return {"XAU/USD":"GOLD_SWEEP", "XAG/USD":"SILVER_BREAK",
            "BRENT":"OIL_RETEST", "WTI":"OIL_RETEST", "NATGAS":"GAS_EXPANSION"}[s]


def plan(profile, histories, now):
    name = rule(profile)
    bars = histories[Timeframe.M5]
    b, prev = bars[-1], bars[-2]
    m15 = [x for x in histories[Timeframe.M15] if x.timestamp+timedelta(minutes=15) <= b.timestamp]
    hourly = [x for x in histories[Timeframe.H1] if x.timestamp+timedelta(hours=1) <= b.timestamp]
    vol = atr(bars)
    evidence = dict(setup=name, profile=profile.profile_id, signal_at=b.timestamp.isoformat())
    def skip(reason):
        return wait(reason, evidence, state="NO_TRIGGER")
    if not isfinite(vol) or vol <= 0 or len(hourly)<21 or len(m15)<21:
        return skip("INSUFFICIENT_CONTEXT")
    side, level = 0, None
    if name in ("YEN_MOMENTUM","EMA_RECLAIM"):
        side = trend(hourly)
        if not side:
            return skip("NO_PRIOR_TREND")
        if name == "YEN_MOMENTUM":
            level = prev.high if side == 1 else prev.low
            crossed = side*(b.close-level)>0
            invalid = "Breaking back through the momentum bar invalidates continuation."
        else:
            level = ema([x.close for x in m15],8)
            crossed = side*(prev.close-level)<=0<side*(b.close-level)
            invalid = "Loss of the reclaim extreme invalidates the EMA recovery."
        evidence.update(level=level, previous=prev.close, close=b.close, direction=side)
        if not crossed:
            return skip("WAIT_DIRECTIONAL_CROSS")
    elif name == "OIL_RETEST":
        n = profile.breakout_lookback
        if len(bars) < n+2:
            return skip("RANGE_INCOMPLETE")
        before = bars[-n-2:-2]
        high, low = max(x.high for x in before), min(x.low for x in before)
        evidence.update(high=high, low=low, breakout_close=prev.close)
        if prev.close > high and b.low<=high<b.close:
            side, level = 1, high
        elif prev.close < low and b.high>=low>b.close:
            side, level = -1, low
        invalid = "A break beyond the immediate retest extreme invalidates the oil breakout."
    else:
        if name == "OPENING_BREAK":
            window = opening_range_window(profile.symbol, now)
            if not window["active"]:
                return skip(window["status"])
            opening = opening_range(profile.symbol,bars,now)
            if not opening or b.timestamp < datetime.fromisoformat(window["session_start"])+timedelta(minutes=30):
                return skip("OPENING_RANGE_INCOMPLETE")
            high, low = opening["high"], opening["low"]
        else:
            n = PARAMETERS["metals_range_bars"] if profile.group=="metals" else profile.breakout_lookback
            prior = m15[-n:] if profile.group=="metals" else bars[-n-1:-1]
            if len(prior) < n:
                return skip("RANGE_INCOMPLETE")
            high, low = max(x.high for x in prior), min(x.low for x in prior)
        evidence.update(high=high, low=low, close=b.close)
        if name == "GOLD_SWEEP":
            if b.low < low < b.close < high and b.high<=high and b.close>b.open:
                side, level = 1, low
            elif b.high > high > b.close > low and b.low>=low and b.close<b.open:
                side, level = -1, high
            invalid = "Trading beyond the swept extreme invalidates the gold rejection."
        else:
            if name == "GAS_EXPANSION":
                evidence.update(prior_atr=atr(bars[:-1]), span=b.high-b.low)
                if b.high-b.low <= evidence["prior_atr"]:
                    return skip("WAIT_RANGE_EXPANSION")
            if prev.close <= high < b.close:
                side, level = 1, high
            elif prev.close >= low > b.close:
                side, level = -1, low
            invalid = "A full break back beyond the trigger extreme invalidates the range break."
    if not side:
        return skip("WAIT_"+name)
    evidence.update(level=level, stop_invalidation=invalid)
    return finish(histories, profile, side, level, vol, evidence, reason=name)
