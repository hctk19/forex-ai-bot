import os
import csv

from data_provider import fetch_ohlc
from trade_logger import update_trade_result
from telegram_engine import send_telegram
from utils import format_price


def check_trade_results():

    if not os.path.isfile("trade_log.csv"):
        return

    with open("trade_log.csv") as f:
        rows = list(csv.reader(f))

    for row in rows[1:]:

        symbol = row[1]
        direction = row[2]
        tp = float(row[4])
        sl = float(row[5])
        result = row[-1]

        if result != "OPEN":
            continue

        candles = fetch_ohlc(symbol)

        if not candles:
            continue

        price = candles[-1]["close"]

        if direction == "BUY":

            if price >= tp:
                update_trade_result(symbol, "TP")
                send_telegram(
                    f"🎯 TP HIT\n{symbol}\nTP: {format_price(tp)}"
                )

            elif price <= sl:
                update_trade_result(symbol, "SL")
                send_telegram(
                    f"⛔ SL HIT\n{symbol}\nSL: {format_price(sl)}"
                )

        elif direction == "SELL":

            if price <= tp:
                update_trade_result(symbol, "TP")
                send_telegram(
                    f"🎯 TP HIT\n{symbol}\nTP: {format_price(tp)}"
                )

            elif price >= sl:
                update_trade_result(symbol, "SL")
                send_telegram(
                    f"⛔ SL HIT\n{symbol}\nSL: {format_price(sl)}"
                )
