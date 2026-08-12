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

from datetime import datetime


def time_statistics():

    performance = load_performance()

    hours = Counter()
    weekdays = Counter()

    hour_tp = Counter()
    weekday_tp = Counter()

    for row in performance:

        if "time" not in row:
            continue

        try:

            dt = datetime.fromisoformat(
                row["time"]
            )

        except:

            continue

        hour = dt.hour

        day = dt.strftime("%A")

        hours[hour] += 1

        weekdays[day] += 1

        if row["result"] == "TP":

            hour_tp[hour] += 1

            weekday_tp[day] += 1

    return {

        "hours": hours,

        "days": weekdays,

        "hour_tp": hour_tp,

        "day_tp": weekday_tp

    }

def print_time_statistics():

    data = time_statistics()

    print("\n")
    print("=" * 60)
    print("⏰ SAAT ANALİZİ")
    print("=" * 60)

    for hour in sorted(data["hours"]):

        total = data["hours"][hour]

        tp = data["hour_tp"][hour]

        wr = 0

        if total:

            wr = round(
                tp / total * 100,
                2
            )

        print(

            f"{hour:02d}:00"

            f" | Trade:{total:3}"

            f" | TP:{tp:3}"

            f" | Win %{wr}"

        )

    print("\n")
    print("=" * 60)
    print("📅 GÜN ANALİZİ")
    print("=" * 60)

    for day in [

        "Monday",

        "Tuesday",

        "Wednesday",

        "Thursday",

        "Friday"

    ]:

        total = data["days"][day]

        tp = data["day_tp"][day]

        wr = 0

        if total:

            wr = round(
                tp / total * 100,
                2
            )

        print(

            f"{day:10}"

            f" | Trade:{total:3}"

            f" | TP:{tp:3}"

            f" | Win %{wr}"

        )


def build_ai_report():

    stats = calculate_statistics()

    symbols = symbol_statistics()

    report = []

    report.append("🤖 AI ANALYTICS")
    report.append("")

    report.append(f"Toplam İşlem : {stats['total_trades']}")
    report.append(f"Win Rate : %{stats['winrate']}")
    report.append("")

    if symbols:

        best_symbol = max(
            symbols.items(),
            key=lambda x: x[1]["WinRate"]
        )

        worst_symbol = min(
            symbols.items(),
            key=lambda x: x[1]["WinRate"]
        )

        report.append("🏆 En Başarılı Parite")

        report.append(
            f"{best_symbol[0]} "
            f"(%{best_symbol[1]['WinRate']})"
        )

        report.append("")

        report.append("📉 En Zayıf Parite")

        report.append(
            f"{worst_symbol[0]} "
            f"(%{worst_symbol[1]['WinRate']})"
        )

        report.append("")

    if stats["winrate"] >= 70:

        report.append("🟢 AI Güven : ÇOK YÜKSEK")

    elif stats["winrate"] >= 60:

        report.append("🟡 AI Güven : YÜKSEK")

    elif stats["winrate"] >= 50:

        report.append("🟠 AI Güven : ORTA")

    else:

        report.append("🔴 AI Güven : DÜŞÜK")

    report.append("")

    report.append("AI Yorumu")

    if stats["winrate"] >= 70:

        report.append(
            "Bot son dönemde oldukça istikrarlı."
        )

    elif stats["winrate"] >= 60:

        report.append(
            "Performans iyi, mevcut filtreler korunabilir."
        )

    elif stats["winrate"] >= 50:

        report.append(
            "Filtre optimizasyonu önerilir."
        )

    else:

        report.append(
            "Strateji yeniden gözden geçirilmeli."
        )

    return "\n".join(report)

if __name__ == "__main__":

    print_report()

    print_time_statistics()

    print()

    print(build_ai_report())

def get_symbol_ai(symbol):

    stats = calculate_statistics()

    symbols = symbol_statistics()

    data = symbols.get(symbol)

    if not data:

        return {
            "winrate": stats["winrate"],
            "symbol_winrate": "-",
            "avg_rr": "-",
            "avg_score": "-",
            "confidence": "Yeni"
        }

    if data["WinRate"] >= 70:

        confidence = "🟢 Yüksek"

    elif data["WinRate"] >= 60:

        confidence = "🟡 İyi"

    elif data["WinRate"] >= 50:

        confidence = "🟠 Orta"

    else:

        confidence = "🔴 Düşük"

    return {

        "winrate": stats["winrate"],

        "symbol_winrate": data["WinRate"],

        "avg_rr": data["AvgRR"],

        "avg_score": data["AvgScore"],

        "confidence": confidence

    }
