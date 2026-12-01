"""Paired M5 paper replay on actual baseline admissions; no order or notification path."""
from datetime import datetime, timedelta
from math import isfinite

STEP = timedelta(minutes=5)
SYMBOLS = {"XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS"}
HORIZON = 24
WAIT_BARS = 6


def outcome(bars, side, entry, stop, target, spread):
    risk = side * (entry - stop)
    if risk <= 0 or side * (target - entry) <= 0:
        return {"status": "INVALID_LEVELS"}
    for bar in bars:
        # Apply the same observed entry spread assumption to both exit paths.
        offset = side * spread / 2
        opening = bar.open - offset
        high, low = bar.high - offset, bar.low - offset
        stop_hit = low <= stop if side == 1 else high >= stop
        tp_hit = high >= target if side == 1 else low <= target
        if side * (opening - stop) <= 0:
            price, status = opening, "SL"
        elif side * (opening - target) >= 0:
            price, status = target, "TP1"
        elif stop_hit and tp_hit:
            return {"status": "AMBIGUOUS"}
        elif stop_hit:
            price, status = stop, "SL"
        elif tp_hit:
            price, status = target, "TP1"
        else:
            continue
        return {"status": status, "r": side * (price - entry) / risk}
    mark = bars[-1].close - side * spread / 2
    return {"status": "HORIZON_CLOSE", "r": side * (mark - entry) / risk}


def compare(row, bars, now):
    opened = datetime.fromisoformat(row["opened_at"])
    signal = datetime.fromisoformat(row["signal_at"])
    start = opened.replace(second=0, microsecond=0, minute=opened.minute // 5 * 5)
    if start < opened:
        start += STEP
    if now < start + HORIZON * STEP:
        return None
    lookup = {b.timestamp: b for b in bars}
    stamps = [signal - STEP, signal] + [start + i * STEP for i in range(HORIZON)]
    if any(t not in lookup for t in stamps):
        return {"status": "INCOMPLETE_HISTORY"}
    if not signal + STEP <= opened < signal + 2 * STEP:
        return {"status": "STALE_SIGNAL"}
    selected = [lookup[t] for t in stamps]
    if len(lookup) != len(bars) or any(not all(isfinite(x) and x > 0 for x in
            (b.open, b.high, b.low, b.close)) or b.low > min(b.open, b.close)
            or b.high < max(b.open, b.close) for b in selected):
        return {"status": "INVALID_HISTORY"}
    previous, trigger, *future = selected
    side, spread = row["side"], row["spread"]
    level = previous.high if side == 1 else previous.low
    if side * (trigger.close - level) <= 0:
        return {"status": "NO_SIGNAL_BAR_BREAK"}
    # Re-enter both arms at observable next opens, with identical TP1/SL and horizon.
    def fill(bar):
        return bar.open + side * spread / 2
    stop, target = row["stop"], row["target"]
    immediate = outcome(future, side, fill(future[0]), stop, target, spread)
    delayed = {"status": "NO_RETEST"}
    for i, bar in enumerate(future[:WAIT_BARS]):
        adverse = bar.low if side == 1 else bar.high
        favorable = bar.high if side == 1 else bar.low
        if side * (adverse - side * spread / 2 - stop) <= 0 or side * (favorable - side * spread / 2 - target) >= 0:
            delayed = {"status": "LEVEL_REACHED_BEFORE_ENTRY"}
            break
        if bar.low <= level <= bar.high and side * (bar.close - level) > 0 and side * (bar.close - bar.open) > 0:
            delayed = outcome(future[i+1:], side, fill(future[i+1]), stop, target, spread)
            break
    return {"status": "COMPARED", "level": level, "immediate": immediate, "retest": delayed}
