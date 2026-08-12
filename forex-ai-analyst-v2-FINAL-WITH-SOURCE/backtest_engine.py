from data_provider import fetch_ohlc
from signal_engine import analyze_symbol


def run_backtest(symbol):

    candles = fetch_ohlc(symbol)

    if not candles:
        print(f"{symbol}: veri alınamadı.")
        return

    total = 0

    for i in range(250, len(candles)):

        signal, _ = analyze_symbol(symbol)

        if signal is None:
            continue

        total += 1

    print("========== BACKTEST ==========")
    print(f"Sembol : {symbol}")
    print(f"Bulunan Sinyal : {total}")
