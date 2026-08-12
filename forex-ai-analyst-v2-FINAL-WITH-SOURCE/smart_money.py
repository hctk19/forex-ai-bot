def false_breakout_bullish(candles):
    if len(candles) < 3:
        return False

    prev_high = candles[-2]["high"]
    last_high = candles[-1]["high"]
    last_close = candles[-1]["close"]

    return last_high > prev_high and last_close < prev_high


def false_breakout_bearish(candles):
    if len(candles) < 3:
        return False

    prev_low = candles[-2]["low"]
    last_low = candles[-1]["low"]
    last_close = candles[-1]["close"]

    return last_low < prev_low and last_close > prev_low


def volatility_expansion(candles, atr_val):
    if len(candles) < 2:
        return False

    last_range = candles[-1]["high"] - candles[-1]["low"]
    prev_range = candles[-2]["high"] - candles[-2]["low"]

    return (
        last_range > prev_range * 1.5
        and last_range > atr_val * 0.8
    )


def atr_squeeze(candles, atr_val):
    if len(candles) < 10:
        return False

    recent_ranges = [
        c["high"] - c["low"]
        for c in candles[-8:-2]
    ]

    avg_range = sum(recent_ranges) / len(recent_ranges)

    return avg_range < atr_val * 0.6
