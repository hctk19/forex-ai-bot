import csv
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from money_manager import get_current_balance

TR_TZ = ZoneInfo("Europe/Istanbul")


def log_trade(signal):

    file_exists = os.path.isfile("trade_log.csv")

    with open("trade_log.csv", "a", newline="") as file:

        writer = csv.writer(file)

        if not file_exists:

            writer.writerow([
                "time",
                "symbol",
                "direction",
                "entry",
                "tp1",
                "tp2",
                "sl",
                "lot",
                "balance",
                "risk_amount",
                "reward_amount",
                "rr",
                "score",
                "rsi",
                "atr_percent",
                "tp1_hit",
                "break_even_active",
                "trailing_active",
                "result"
            ])

        writer.writerow([
            datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M"),

            signal["symbol"],
            signal["direction"],

            signal["price"],
            signal["tp1"],
            signal["tp2"],
            signal["sl"],

            signal["lot"],

            get_current_balance(),

            signal["risk_amount"],

            signal["reward_amount"],

            signal["rr"],

            signal["score"],

            round(signal["rsi"], 2),

            round(signal["atr_ratio"] * 100, 2),

            False,

            False,

            False,

            "OPEN"
        ])


def update_trade_result(symbol, result):

    rows = []

    with open("trade_log.csv", "r") as file:

        reader = csv.reader(file)
        rows = list(reader)

    for i in range(len(rows) - 1, 0, -1):

        if rows[i][1] == symbol and rows[i][-1] == "OPEN":

            rows[i][-1] = result
            break

    with open("trade_log.csv", "w", newline="") as file:

        writer = csv.writer(file)
        writer.writerows(rows)

def update_trade_flags(
    symbol,
    tp1_hit=None,
    break_even=None,
    trailing=None
):

    rows = []

    with open("trade_log.csv", "r") as file:

        reader = csv.reader(file)
        rows = list(reader)

    for i in range(len(rows) - 1, 0, -1):

        if rows[i][1] == symbol and rows[i][18] == "OPEN":

            if tp1_hit is not None:
                rows[i][15] = str(tp1_hit)

            if break_even is not None:

                rows[i][16] = str(break_even)

                # Stop Loss'u Entry Price'a taşı
                rows[i][6] = rows[i][3]

            if trailing is not None:
                rows[i][17] = str(trailing)

            break

    with open("trade_log.csv", "w", newline="") as file:

        writer = csv.writer(file)
        writer.writerows(rows)

def has_open_trade(symbol):

    if not os.path.isfile("trade_log.csv"):
        return False

    with open("trade_log.csv") as f:

        rows = list(csv.reader(f))

    for row in rows[1:]:

        if (
            row[1] == symbol
            and row[18] == "OPEN"
        ):
            return True

    return False

def update_stop_loss(symbol, new_sl):

    rows = []

    with open("trade_log.csv", "r") as file:

        reader = csv.reader(file)
        rows = list(reader)

    for i in range(len(rows) - 1, 0, -1):

        if rows[i][1] == symbol and rows[i][18] == "OPEN":

            rows[i][6] = str(new_sl)
            break

    with open("trade_log.csv", "w", newline="") as file:

        writer = csv.writer(file)
        writer.writerows(rows)
