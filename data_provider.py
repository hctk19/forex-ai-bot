import requests
import yfinance as yf

from config import TWELVE_KEY
from symbol_manager import SYMBOLS

def fetch_ohlc(symbol: str, interval="15min", outputsize=120):
    try:

        if symbol not in SYMBOLS:
            print(f"[ERROR] Unknown symbol: {symbol}")
            return []

        yf_symbol = SYMBOLS[symbol]["yf"]
        
        print(f"DOWNLOADING: {yf_symbol}")
        
        interval = interval.replace("min", "m")
        
        data = yf.download(
            yf_symbol,
            interval=interval,
            period="5d",
            progress=False
        )
        
        print(f"SYMBOL = [{symbol}]")
        if symbol == "BRENT":

            ticker = yf.Ticker("BZ=F")

            print("\n========== DOWNLOAD ==========")
            print(data.tail(2)[["Open", "High", "Low", "Close"]])

            print("\n========== HISTORY ==========")
            print(
                ticker.history(
                    period="5d",
                    interval="15m"
                ).tail(2)
            )

        if data is None or data.empty:

            print(
                f"{symbol} -> {yf_symbol} veri bulunamadı"
            )

            return []

        # MULTIINDEX FIX
        if hasattr(data.columns, "levels"):
            data.columns = data.columns.get_level_values(0)

        candles = []

        for index, row in data.iterrows():
            candles.append({
                "datetime": str(index),
                "open": float(row["Open"]),
                "high": float(row["High"]),
                "low": float(row["Low"]),
                "close": float(row["Close"])
            })

        print("\n===== LAST 10 CANDLES =====")

        if symbol == "XAU/USD":
            for c in candles[-10:]:
                print(
                    c["datetime"],
                    c["open"],
                    c["high"],
                    c["low"],
                    c["close"]
                )

        return candles

    except Exception as e:
        print(f"{symbol} veri alınamadı: {e}")
        return []
        
def fetch_ohlc_tf(symbol: str, interval="1h", outputsize=120):
    url = "https://api.twelvedata.com/time_series"
    if symbol not in SYMBOLS:
        return None

    td_symbol = SYMBOLS[symbol]["twelvedata"]

    params = {
        "symbol": td_symbol,
        "interval": interval,
        "outputsize": outputsize,
        "apikey": TWELVE_KEY,
        "format": "JSON"
    }

    r = requests.get(url, params=params, timeout=20)
    data = r.json()

    if "values" not in data:
        return None

    values = list(reversed(data["values"]))

    print(f"{symbol} {interval} -> {len(values)} candles")

    candles = []
    for v in values:
        candles.append({
            "datetime": v["datetime"],
            "open": float(v["open"]),
            "high": float(v["high"]),
            "low": float(v["low"]),
            "close": float(v["close"]),
        })

    return candles
