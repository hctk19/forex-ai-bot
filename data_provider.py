import requests
import yfinance as yf

from config import TWELVE_KEY
def fetch_ohlc(symbol: str, interval="15min", outputsize=120):
    try:

        symbol_map = {

            # ======================
            # METALS
            # ======================

            "XAU/USD": "GC=F",
            "XAG/USD": "SI=F",

            # ======================
            # CRYPTO
            # ======================

            "BTC/USD": "BTC-USD",
            "ETH/USD": "ETH-USD",

            # ======================
            # INDICES
            # ======================

            "SPX500": "^GSPC",
            "NAS100": "^NDX",
            "US30": "^DJI",
            "GER40": "^GDAXI",
            "UK100": "^FTSE",
            "JPN225": "^N225",

            # ======================
            # ENERGY
            # ======================

            "BRENT": "BZ=F",
            "WTI": "CL=F",
            "NATGAS": "NG=F",

        }
        yf_symbol = symbol_map.get(symbol, symbol.replace("/", "") + "=X")
        
        print(f"DOWNLOADING: {yf_symbol}")
        data = yf.download(
            yf_symbol,
            interval="15m",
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

        return candles

    except Exception as e:
        print(f"{symbol} veri alınamadı: {e}")
        return []
        
def fetch_ohlc_tf(symbol: str, interval="1h", outputsize=120):
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": symbol,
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
