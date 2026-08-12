import csv
import json
import os

PERFORMANCE_FILE = "performance.csv"
OUTPUT_FILE = "ai_weights.json"


DEFAULT_WEIGHTS = {
    "RSI": 18,
    "EMA": 8,
    "MACD": 8,
    "ATR": 10,
    "MOMENTUM": 8,
    "LIQUIDITY": 18,
    "FALSE_BREAKOUT": 10,
    "VOLATILITY": 8,
    "SQUEEZE": 6,
    "DISPLACEMENT": 16,
    "PD_ZONE": 12,
    "TREND_1H": 8,
    "TREND_4H": 15,
    "TREND_STRENGTH": 10
}


def initialize_weights():

    if os.path.isfile(OUTPUT_FILE):
        return

    with open(OUTPUT_FILE, "w") as f:
        json.dump(DEFAULT_WEIGHTS, f, indent=4)


def load_weights():

    initialize_weights()

    with open(OUTPUT_FILE) as f:
        return json.load(f)


def save_weights(weights):

    with open(OUTPUT_FILE, "w") as f:
        json.dump(weights, f, indent=4)


def train_weights():

    initialize_weights()

    if not os.path.isfile(PERFORMANCE_FILE):
        return DEFAULT_WEIGHTS

    with open(PERFORMANCE_FILE) as f:
        rows = list(csv.DictReader(f))

    if len(rows) < 30:
        return load_weights()

    tp = sum(1 for r in rows if r["result"] == "TP")
    sl = sum(1 for r in rows if r["result"] == "SL")

    total = tp + sl

    if total == 0:
        return load_weights()

    winrate = tp / total

    weights = load_weights()

    if winrate >= 0.70:

        factor = 1.05

    elif winrate >= 0.60:

        factor = 1.02

    elif winrate >= 0.50:

        factor = 1.00

    else:

        factor = 0.97

    for key in weights:

        value = weights[key] * factor

        value = max(4, min(25, round(value)))

        weights[key] = value

    save_weights(weights)

    print("========== AI LEARNING ==========")
    print(f"Trades   : {total}")
    print(f"Win Rate : {winrate*100:.2f}%")
    print("Yeni ağırlıklar kaydedildi.")
    print("================================")

    return weights


if __name__ == "__main__":

    train_weights()
