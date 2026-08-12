from data_provider import fetch_ohlc_tf
from indicators import ema


def get_market_trend(symbol):

    trend = {
        "4h": "neutral",
        "1h": "neutral",
        "15m": "neutral",
        "strength": 0
    }

    timeframes = {
        "4h": "4h",
        "1h": "1h",
        "15m": "15min"
    }

    strength = 0

    for key, tf in timeframes.items():

        candles = fetch_ohlc_tf(symbol, tf)

        if not candles or len(candles) < 220:
            continue
            
        closes = [c["close"] for c in candles]

        ema50 = ema(closes, 50)
        ema200 = ema(closes, 200)

        if ema50 is None or ema200 is None:
            continue

        price = closes[-1]

        if ema50 > ema200:

            trend[key] = "bullish"

            if price > ema50:
                strength += 15

            if ema50 > ema200 * 1.002:
                strength += 10

        elif ema50 < ema200:

            trend[key] = "bearish"

            if price < ema50:
                strength += 15

            if ema50 < ema200 * 0.998:
                strength += 10

    trend["strength"] = min(strength, 100)

    return trend
