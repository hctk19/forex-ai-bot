import os
import csv

from data_provider import fetch_ohlc
from trade_logger import (
    update_trade_result,
    update_trade_flags,
    update_stop_loss,
)
from telegram_engine import send_telegram
from utils import format_price
from money_manager import update_balance_after_trade
from performance_engine import save_trade_result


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

        tp1_hit = (
            row[15] == "True"
        )

        break_even_active = (
            row[16] == "True"
        )

        trailing_active = (
            row[17] == "True"
        )

        result = row[18]

        if result != "OPEN":
            continue

        candles = fetch_ohlc(symbol)

        if not candles:
            continue

        price = candles[-1]["close"]

        print(
            f"MONITOR DEBUG | {symbol} | "
            f"Price={price} | "
            f"TP1={signal['tp1']} | "
            f"TP2={signal['tp2']} | "
            f"SL={signal['sl']}"
        )
        
        # =========================
        # BUY
        # =========================

        if direction == "BUY":

            if price >= tp1 and not tp1_hit:

                update_trade_flags(
                    symbol,
                    tp1_hit=True,
                    break_even=True,
                    trailing=True
                )

                sl = price

                send_telegram(
                    f"""✅ TP1 HIT

📈 {symbol}

🎯 TP1 : {format_price(tp1)}

🔒 Stop Break Even'a çek."""
                )

            elif trailing_active and price > tp1:

                new_sl = price - abs(tp2 - tp1) * 0.25

                if new_sl > sl:

                    update_stop_loss(
                        symbol,
                        new_sl
                    )

                    sl = new_sl

            elif price >= tp2:

                update_trade_result(symbol, "TP")

                save_trade_result(
                    symbol,
                    "TP",
                    direction,
                    score,
                    rr,
                    risk_amount,
                    reward_amount
                )

                new_balance = update_balance_after_trade("TP")

                send_telegram(
                    f"""🏆 TP2 HIT

📈 {symbol}

💰 Yeni Bakiye : {new_balance:.2f}$"""
                )

            elif price <= sl:

                update_trade_result(symbol, "SL")

                save_trade_result(
                    symbol,
                    "SL",
                    direction,
                    score,
                    rr,
                    risk_amount,
                    reward_amount
                )

                new_balance = update_balance_after_trade("SL")

                send_telegram(
                    f"""⛔ STOP LOSS

📉 {symbol}

💰 Yeni Bakiye : {new_balance:.2f}$"""
                )
        # =========================
        # SELL
        # =========================

        elif direction == "SELL":

            if price <= tp1 and not tp1_hit:

                update_trade_flags(
                    symbol,
                    tp1_hit=True,
                    break_even=True,
                    trailing=True
                )

                sl = price

                send_telegram(
                    f"""✅ TP1 HIT

📉 {symbol}

🎯 TP1 : {format_price(tp1)}

🔒 Stop Break Even'a çek."""
                )

            elif trailing_active and price < tp1:

                new_sl = price + abs(tp2 - tp1) * 0.25

                if new_sl < sl:

                    update_stop_loss(
                        symbol,
                        new_sl
                    )

                    sl = new_sl

            elif price <= tp2:

                update_trade_result(symbol, "TP")

                save_trade_result(
                    symbol,
                    "TP",
                    direction,
                    score,
                    rr,
                    risk_amount,
                    reward_amount
                )

                new_balance = update_balance_after_trade("TP")

                send_telegram(
                    f"""🏆 TP2 HIT

📉 {symbol}

💰 Yeni Bakiye : {new_balance:.2f}$"""
                )

            elif price >= sl:

                update_trade_result(symbol, "SL")

                save_trade_result(
                    symbol,
                    "SL",
                    direction,
                    score,
                    rr,
                    risk_amount,
                    reward_amount
                )

                new_balance = update_balance_after_trade("SL")

                send_telegram(
                    f"""⛔ STOP LOSS

📉 {symbol}

💰 Yeni Bakiye : {new_balance:.2f}$"""
                )
