from datetime import datetime
import csv
import os


FILE_NAME = "performance.csv"


def initialize_performance():

    if os.path.isfile(FILE_NAME):
        return

    with open(FILE_NAME, "w", newline="") as f:

        writer = csv.writer(f)

        writer.writerow([
            "time",
            "symbol",
            "result",
            "direction",
            "score",
            "rr",
            "risk_amount",
            "reward_amount"
        ])

def save_trade_result(
    symbol,
    result,
    direction,
    score,
    rr,
    risk_amount,
    reward_amount
):

    initialize_performance()

    with open(FILE_NAME, "a", newline="") as f:

        writer = csv.writer(f)

        writer.writerow([
            datetime.now().strftime("%Y-%m-%d %H:%M"),
            symbol,
            result,
            direction,
            score,
            rr,
            risk_amount,
            reward_amount
        ])

def get_statistics():

    initialize_performance()

    with open(FILE_NAME) as f:

        rows = list(csv.DictReader(f))

    if len(rows) == 0:

        return {
            "total": 0,
            "tp": 0,
            "sl": 0,
            "winrate": 0
        }

    tp = sum(1 for r in rows if r["result"] == "TP")
    sl = sum(1 for r in rows if r["result"] == "SL")

    return {
        "total": len(rows),
        "tp": tp,
        "sl": sl,
        "winrate": round(tp / len(rows) * 100, 2)
    }
