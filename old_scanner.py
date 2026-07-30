"""
Market Scanner

Görevi:
- Market verisi toplamak
- Teknik analiz verisi üretmek

Karar vermez.
Risk hesaplamaz.
Telegram göndermez.
AI kullanmaz.
"""

import os
import requests
import yfinance as yf
import math


TWELVE_KEY = os.getenv("TWELVE_KEY", "")


def log(msg):
    print(f"[SCANNER] {msg}", flush=True)


# =========================
# MARKET DATA
# =========================

def fetch_ohlc(symbol: str):

    try:

        symbol_map = {

            "XAU/USD": "GC=F",
            "XAG/USD": "SI=F",

            "BTC/USD": "BTC-USD",
            "ETH/USD": "ETH-USD",

            "NAS100": "^NDX",
            "US30": "^DJI",
            "SPX": "^GSPC",

            "GER40": "^GDAXI",
            "UK100": "^FTSE",

            "USOIL": "CL=F",
            "UKOIL": "BZ=F",
            "NATGAS": "NG=F"

        }


        yf_symbol = symbol_map.get(
            symbol,
            symbol.replace("/", "") + "=X"
        )


        data = yf.download(
            yf_symbol,
            interval="15m",
            period="5d",
            progress=False
        )


        if data is None or data.empty:
            return []


        if hasattr(data.columns, "levels"):
            data.columns = data.columns.get_level_values(0)


        candles = []


        for index,row in data.iterrows():

            candles.append({

                "datetime": str(index),

                "open": float(row["Open"]),

                "high": float(row["High"]),

                "low": float(row["Low"]),

                "close": float(row["Close"]),

                "volume": float(row.get("Volume",0))

            })


        return candles


    except Exception as e:

        log(f"{symbol} veri hatası: {e}")

        return []



def fetch_ohlc_tf(symbol, interval="1h", outputsize=120):

    try:

        url="https://api.twelvedata.com/time_series"


        params={

            "symbol":symbol,

            "interval":interval,

            "outputsize":outputsize,

            "apikey":TWELVE_KEY,

            "format":"JSON"

        }


        r=requests.get(
            url,
            params=params,
            timeout=20
        )


        data=r.json()


        if "values" not in data:
            return []


        values=list(
            reversed(data["values"])
        )


        candles=[]


        for v in values:

            candles.append({

                "datetime":v["datetime"],

                "open":float(v["open"]),

                "high":float(v["high"]),

                "low":float(v["low"]),

                "close":float(v["close"])

            })


        return candles


    except Exception as e:

        log(f"TF veri hatası {symbol}: {e}")

        return []
# =========================
# INDICATORS
# =========================

def sma(values, period):

    if len(values) < period:
        return None

    return sum(values[-period:]) / period



def ema(values, period):

    if len(values) < period:
        return None

    multiplier = 2 / (period + 1)

    ema_value = sum(values[:period]) / period


    for price in values[period:]:

        ema_value = (
            price * multiplier
            +
            ema_value * (1 - multiplier)
        )


    return ema_value



def stddev(values, period):

    if len(values) < period:
        return None


    data = values[-period:]

    mean = sum(data) / period


    variance = sum(
        (x - mean) ** 2
        for x in data
    ) / period


    return math.sqrt(variance)



def bollinger_bands(
        closes,
        period=20,
        mult=2
):

    middle = sma(
        closes,
        period
    )


    deviation = stddev(
        closes,
        period
    )


    if middle is None or deviation is None:
        return None,None,None


    upper = middle + (
        deviation * mult
    )


    lower = middle - (
        deviation * mult
    )


    return lower,middle,upper



def rsi(
        closes,
        period=14
):

    if len(closes) < period + 1:
        return None


    gains=[]
    losses=[]


    for i in range(1,period+1):

        diff = closes[i]-closes[i-1]

        gains.append(
            max(diff,0)
        )

        losses.append(
            abs(min(diff,0))
        )


    avg_gain=sum(gains)/period
    avg_loss=sum(losses)/period



    for i in range(period+1,len(closes)):

        diff=closes[i]-closes[i-1]

        gain=max(diff,0)

        loss=abs(min(diff,0))


        avg_gain=(
            (avg_gain*(period-1))
            +
            gain
        ) / period


        avg_loss=(
            (avg_loss*(period-1))
            +
            loss
        ) / period



    if avg_loss==0:
        return 100


    rs=avg_gain/avg_loss


    return 100-(100/(1+rs))



def macd(
        closes,
        fast=12,
        slow=26,
        signal=9
):

    if len(closes)<slow+signal:
        return None,None,None


    macd_values=[]


    for i in range(slow,len(closes)+1):

        subset=closes[:i]


        fast_ema=ema(
            subset,
            fast
        )

        slow_ema=ema(
            subset,
            slow
        )


        macd_values.append(
            fast_ema-slow_ema
        )



    macd_line=macd_values[-1]


    signal_line=ema(
        macd_values,
        signal
    )


    histogram=None


    if signal_line:
        histogram=(
            macd_line-signal_line
        )


    return (
        macd_line,
        signal_line,
        histogram
    )



def atr(
        candles,
        period=14
):

    if len(candles)<period+1:
        return None


    trs=[]


    for i in range(1,len(candles)):

        high=candles[i]["high"]

        low=candles[i]["low"]

        prev_close=candles[i-1]["close"]


        tr=max(
            high-low,
            abs(high-prev_close),
            abs(low-prev_close)
        )


        trs.append(tr)



    return sum(
        trs[-period:]
    ) / period
# =========================
# MARKET ANALYSIS
# =========================

def trend_direction(closes):

    ema50 = ema(closes, 50)
    ema200 = ema(closes, 200)


    if ema50 is None or ema200 is None:
        return "NEUTRAL"


    if ema50 > ema200:
        return "UP"


    elif ema50 < ema200:
        return "DOWN"


    return "NEUTRAL"



def market_regime(candles):

    if len(candles) < 60:
        return "UNKNOWN"


    closes = [
        c["close"]
        for c in candles
    ]


    ema50_value = ema(
        closes,
        50
    )


    ema200_value = ema(
        closes,
        200
    )


    if ema50_value is None or ema200_value is None:
        return "UNKNOWN"



    difference = abs(
        ema50_value - ema200_value
    ) / ema200_value



    if difference > 0.0025:
        return "TREND"


    return "RANGE"



# =========================
# MAIN SCANNER FUNCTION
# =========================

def scan_market(symbol):

    candles = fetch_ohlc(symbol)


    if not candles or len(candles) < 50:

        return None



    closes = [
        c["close"]
        for c in candles
    ]


    price = closes[-1]


    ema20_value = ema(
        closes,
        20
    )


    ema50_value = ema(
        closes,
        50
    )


    ema200_value = ema(
        closes,
        200
    )


    rsi_value = rsi(
        closes
    )


    macd_line, signal_line, histogram = macd(
        closes
    )


    atr_value = atr(
        candles
    )


    lower, middle, upper = bollinger_bands(
        closes
    )


    trend = trend_direction(
        closes
    )


    regime = market_regime(
        candles
    )


    result = {

        "symbol": symbol,

        "price": price,

        "trend": trend,

        "regime": regime,


        "ema20": ema20_value,

        "ema50": ema50_value,

        "ema200": ema200_value,


        "rsi": rsi_value,


        "macd": macd_line,

        "macd_signal": signal_line,

        "macd_histogram": histogram,


        "atr": atr_value,


        "bollinger_lower": lower,

        "bollinger_middle": middle,

        "bollinger_upper": upper,


        "candles": candles

    }


    return result



# =========================
# TEST
# =========================

if __name__ == "__main__":

    test = scan_market("XAU/USD")

    print(test)
