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
        tp1 = float(row[4])
        tp2 = float(row[5])
        sl = float(row[6])

        lot = float(row[7])
        balance = float(row[8])

        risk_amount = float(row[9])
        reward_amount = float(row[10])

        rr = float(row[11])

        score = float(row[12])

        rsi = float(row[13])

        atr_percent = float(row[14])

        break_even = (
            row[15] == "True"
        )

        trailing = (
            row[16] == "True"
        )

        result = row[17]

        if result != "OPEN":
            continue

        candles = fetch_ohlc(symbol)

        if not candles:
            continue

            if price >= tp1 and not tp1_hit:

                tp1_hit = True

                send_telegram(
                    f"""✅ TP1 HIT

📈 {symbol}

🎯 TP1 : {format_price(tp1)}

🔒 Stop Break Even'a çek."""
                )
        
        price = candles[-1]["close"]
        tp1_hit = False
        # =========================
        # BUY
        # =========================

        if direction == "BUY":

            if price >= tp2:

                update_trade_result(symbol, "TP")

                new_balance = update_balance_after_trade("TP")

                send_telegram(
                    f"""🎯 TP HIT

📈 {symbol}

TP2 : {format_price(tp2)}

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

            if price <= tp2:

                update_trade_result(symbol, "TP")

                new_balance = update_balance_after_trade("TP")

                send_telegram(
                    f"""🎯 TP HIT

📈 {symbol}

TP2 : {format_price(tp2)}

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
