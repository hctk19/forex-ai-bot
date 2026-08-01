from data_provider import fetch_ohlc_tf
from indicators import ema


def get_market_trend(symbol):

    trend = {
        "4h": "neutral",
        "1h": "neutral",
        "15m": "neutral"
    }

    timeframes = {
        "4h": "4h",
        "1h": "1h",
        "15m": "15min"
    }

    for key, tf in timeframes.items():

        candles = fetch_ohlc_tf(symbol, tf)

        if not candles or len(candles) < 220:
            continue

        closes = [c["close"] for c in candles]

        ema50 = ema(closes, 50)
        ema200 = ema(closes, 200)

        if ema50 > ema200:
            trend[key] = "bullish"

        elif ema50 < ema200:
            trend[key] = "bearish"

    return trend
