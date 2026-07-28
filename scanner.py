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
