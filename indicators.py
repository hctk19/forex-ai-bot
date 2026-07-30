import math


def sma(values, period):
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def ema(values, period):
    if len(values) < period:
        return None

    k = 2 / (period + 1)
    ema_val = sum(values[:period]) / period

    for price in values[period:]:
        ema_val = price * k + ema_val * (1 - k)

    return ema_val


def stddev(values, period):
    if len(values) < period:
        return None

    vals = values[-period:]
    mean = sum(vals) / period
    variance = sum((x - mean) ** 2 for x in vals) / period

    return math.sqrt(variance)


def bollinger_bands(closes, period=20, mult=2):
    mid = sma(closes, period)
    sd = stddev(closes, period)

    if mid is None or sd is None:
        return None, None, None

    upper = mid + mult * sd
    lower = mid - mult * sd

    return lower, mid, upper


def rsi(closes, period=14):
    if len(closes) < period + 1:
        return None

    gains = []
    losses = []

    for i in range(1, period + 1):
        diff = closes[i] - closes[i - 1]
        gains.append(max(diff, 0))
        losses.append(abs(min(diff, 0)))

    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    for i in range(period + 1, len(closes)):
        diff = closes[i] - closes[i - 1]

        gain = max(diff, 0)
        loss = abs(min(diff, 0))

        avg_gain = ((avg_gain * (period - 1)) + gain) / period
        avg_loss = ((avg_loss * (period - 1)) + loss) / period

    if avg_loss == 0:
        return 100.0

    rs = avg_gain / avg_loss

    return 100 - (100 / (1 + rs))


def macd(closes, fast=12, slow=26, signal=9):
    if len(closes) < slow + signal:
        return None, None, None

    macd_series = []

    for i in range(slow, len(closes) + 1):
        subset = closes[:i]
        fast_ema = ema(subset, fast)
        slow_ema = ema(subset, slow)
        macd_series.append(fast_ema - slow_ema)

    signal_line = ema(macd_series, signal)
    macd_line = macd_series[-1]
    histogram = macd_line - signal_line if signal_line is not None else None

    return macd_line, signal_line, histogram


def atr(candles, period=14):
    if len(candles) < period + 1:
        return None

    trs = []

    for i in range(1, len(candles)):
        high = candles[i]["high"]
        low = candles[i]["low"]
        prev_close = candles[i - 1]["close"]

        tr = max(
            high - low,
            abs(high - prev_close),
            abs(low - prev_close),
        )

        trs.append(tr)

    if len(trs) < period:
        return None

    return sum(trs[-period:]) / period


def trend_direction(closes):
    ema50 = ema(closes, 50)
    ema200 = ema(closes, 200)

    if ema50 is None or ema200 is None:
        return "NEUTRAL"

    if ema50 > ema200:
        return "UP"

    if ema50 < ema200:
        return "DOWN"

    return "NEUTRAL"
