from indicators import (
    ema,
    bollinger_bands,
    rsi,
    macd,
    atr,
    trend_direction,
)

from price_action import (
    liquidity_sweep_long,
    liquidity_sweep_short,
    displacement_bullish,
    displacement_bearish,
)

from smart_money import (
    false_breakout_bullish,
    false_breakout_bearish,
    volatility_expansion,
    atr_squeeze,
)

from config import *

def market_regime(candles):

    if len(candles) < 60:
        return "UNKNOWN"

    closes = [c["close"] for c in candles]

    ema50_val = ema(closes, 50)
    ema200_val = ema(closes, 200)

    if ema50_val is None or ema200_val is None:
        return "UNKNOWN"

    diff = abs(ema50_val - ema200_val) / ema200_val

    if diff > 0.0025:
        return "TREND"
    else:
        return "RANGE"
def liquidity_sweep(candles):

    if len(candles) < 5:
        return False

    last = candles[-1]
    prev_high = max(c["high"] for c in candles[-5:-1])
    prev_low = min(c["low"] for c in candles[-5:-1])

    if last["high"] > prev_high or last["low"] < prev_low:
        return True

    return False


def displacement_candle(candle):

    body = abs(candle["close"] - candle["open"])
    full = candle["high"] - candle["low"]

    if full == 0:
        return False

    body_ratio = body / full

    return body_ratio > 0.65
    
def premium_discount_zone(candles, lookback=50):

    if len(candles) < lookback:
        return None

    highs = [c["high"] for c in candles[-lookback:]]
    lows = [c["low"] for c in candles[-lookback:]]

    range_high = max(highs)
    range_low = min(lows)

    equilibrium = (range_high + range_low) / 2

    price = candles[-1]["close"]

    if price < equilibrium:
        return "DISCOUNT"
    else:
        return "PREMIUM"
