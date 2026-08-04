import csv
import os
from collections import Counter, defaultdict

TRADE_LOG = "trade_log.csv"
PERFORMANCE = "performance.csv"


def load_trade_log():

    if not os.path.isfile(TRADE_LOG):
        return []

    with open(TRADE_LOG, newline="") as f:
        return list(csv.DictReader(f))


def load_performance():

    if not os.path.isfile(PERFORMANCE):
        return []

    with open(PERFORMANCE, newline="") as f:
        return list(csv.DictReader(f))


def calculate_statistics():

    trades = load_trade_log()
    performance = load_performance()

    stats = {}

    stats["total_trades"] = len(performance)

    tp = sum(
        1
        for row in performance
        if row["result"] == "TP"
    )

    sl = sum(
        1
        for row in performance
        if row["result"] == "SL"
    )

    stats["tp"] = tp
    stats["sl"] = sl

    if tp + sl:

        stats["winrate"] = round(
            tp / (tp + sl) * 100,
            2
        )

    else:

        stats["winrate"] = 0

    buy = sum(
        1
        for row in performance
        if row["direction"] == "BUY"
    )

    sell = sum(
        1
        for row in performance
        if row["direction"] == "SELL"
    )

    stats["buy"] = buy
    stats["sell"] = sell

    return stats

def symbol_statistics():

    performance = load_performance()

    result = defaultdict(
        lambda: {
            "TP": 0,
            "SL": 0,
            "BUY": 0,
            "SELL": 0,
            "TOTAL": 0,
            "RR": [],
            "SCORE": []
        }
    )

    for row in performance:

        symbol = row["symbol"]

        result[symbol]["TOTAL"] += 1

        if row["result"] == "TP":
            result[symbol]["TP"] += 1

        elif row["result"] == "SL":
            result[symbol]["SL"] += 1

        if row["direction"] == "BUY":
            result[symbol]["BUY"] += 1

        elif row["direction"] == "SELL":
            result[symbol]["SELL"] += 1

        try:
            result[symbol]["RR"].append(
                float(row["rr"])
            )
        except:
            pass

        try:
            result[symbol]["SCORE"].append(
                float(row["score"])
            )
        except:
            pass

    report = {}

    for symbol, data in result.items():

        total = data["TP"] + data["SL"]

        if total:

            winrate = round(
                data["TP"] / total * 100,
                2
            )

        else:

            winrate = 0

        avg_rr = 0

        if data["RR"]:

            avg_rr = round(
                sum(data["RR"]) / len(data["RR"]),
                2
            )

        avg_score = 0

        if data["SCORE"]:

            avg_score = round(
                sum(data["SCORE"]) / len(data["SCORE"]),
                2
            )

        report[symbol] = {

            "Trades": data["TOTAL"],

            "TP": data["TP"],

            "SL": data["SL"],

            "BUY": data["BUY"],

            "SELL": data["SELL"],

            "WinRate": winrate,

            "AvgRR": avg_rr,

            "AvgScore": avg_score

        }

    return report

def print_report():

    stats = calculate_statistics()

    symbols = symbol_statistics()

    print("\n" + "=" * 60)
    print("📊 BOT ANALYTICS REPORT")
    print("=" * 60)

    print(f"Toplam İşlem : {stats['total_trades']}")
    print(f"TP           : {stats['tp']}")
    print(f"SL           : {stats['sl']}")
    print(f"Win Rate     : %{stats['winrate']}")
    print(f"BUY          : {stats['buy']}")
    print(f"SELL         : {stats['sell']}")

    print("\n🏆 EN İYİ PARİTELER")

    best = sorted(
        symbols.items(),
        key=lambda x: x[1]["WinRate"],
        reverse=True
    )

    for symbol, data in best[:5]:

        print(
            f"{symbol:10} | "
            f"Win %{data['WinRate']:5} | "
            f"Trades {data['Trades']:3} | "
            f"RR {data['AvgRR']}"
        )

    print("\n📉 EN KÖTÜ PARİTELER")

    worst = sorted(
        symbols.items(),
        key=lambda x: x[1]["WinRate"]
    )

    for symbol, data in worst[:5]:

        print(
            f"{symbol:10} | "
            f"Win %{data['WinRate']:5} | "
            f"Trades {data['Trades']:3} | "
            f"RR {data['AvgRR']}"
        )

    print("=" * 60)

if __name__ == "__main__":

    print_report()
