def liquidity_sweep_long(candles):
    if len(candles) < 3:
        return False

    prev_low = candles[-2]["low"]
    current_low = candles[-1]["low"]
    current_close = candles[-1]["close"]

    return current_low < prev_low and current_close > prev_low


def liquidity_sweep_short(candles):
    if len(candles) < 3:
        return False

    prev_high = candles[-2]["high"]
    current_high = candles[-1]["high"]
    current_close = candles[-1]["close"]

    return current_high > prev_high and current_close < prev_high


def displacement_bullish(candles):
    if len(candles) < 2:
        return False

    last = candles[-1]

    body = abs(last["close"] - last["open"])
    wick = last["high"] - last["low"]

    if wick == 0:
        return False

    return (
        last["close"] > last["open"]
        and body / wick > 0.7
    )


def displacement_bearish(candles):
    if len(candles) < 2:
        return False

    last = candles[-1]

    body = abs(last["close"] - last["open"])
    wick = last["high"] - last["low"]

    if wick == 0:
        return False

    return (
        last["close"] < last["open"]
        and body / wick > 0.7
    )
