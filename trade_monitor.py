import os
import csv

from data_provider import fetch_ohlc
from trade_logger import update_trade_result
from telegram_engine import send_telegram
from utils import format_price
from money_manager import update_balance_after_trade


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

        # =========================
        # BUY
        # =========================

        if direction == "BUY":

            if price >= tp:

                update_trade_result(symbol, "TP")

                new_balance = update_balance_after_trade("TP")

                send_telegram(
                    f"""🎯 TP HIT

📈 {symbol}

TP : {format_price(tp)}

💰 Yeni Bakiye : {new_balance:.2f}$"""
                )

            elif price <= sl:

                update_trade_result(symbol, "SL")

                new_balance = update_balance_after_trade("SL")

                send_telegram(
                    f"""⛔ SL HIT

📉 {symbol}

SL : {format_price(sl)}

💰 Yeni Bakiye : {new_balance:.2f}$"""
                )

        # =========================
        # SELL
        # =========================

        elif direction == "SELL":

            if price <= tp:

                update_trade_result(symbol, "TP")

                new_balance = update_balance_after_trade("TP")

                send_telegram(
                    f"""🎯 TP HIT

📈 {symbol}

TP : {format_price(tp)}

💰 Yeni Bakiye : {new_balance:.2f}$"""
                )

            elif price >= sl:

                update_trade_result(symbol, "SL")

                new_balance = update_balance_after_trade("SL")

                send_telegram(
                    f"""⛔ SL HIT

📉 {symbol}

SL : {format_price(sl)}

💰 Yeni Bakiye : {new_balance:.2f}$"""
                )
