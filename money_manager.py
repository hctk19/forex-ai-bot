import json
import math
import os

ACCOUNT_FILE = "balance.json"


def load_account():

    if not os.path.isfile(ACCOUNT_FILE):

        account = {
            "balance": 400,
            "risk_percent": 9,
            "target_percent": 15
        }

        with open(ACCOUNT_FILE, "w") as f:
            json.dump(account, f, indent=4)

        return account

    with open(ACCOUNT_FILE, "r") as f:
        return json.load(f)


def save_account(account):

    with open(ACCOUNT_FILE, "w") as f:
        json.dump(account, f, indent=4)


def update_balance_after_trade(result):

    account = load_account()

    if result == "TP":

        account["balance"] = round(
            account["balance"] * (1 + account["target_percent"] / 100),
            2
        )

    elif result == "SL":

        account["balance"] = round(
            account["balance"] * (1 - account["risk_percent"] / 100),
            2
        )

    save_account(account)

    return account["balance"]


def calculate_position_size(symbol, entry, sl):

    account = load_account()

    balance = account["balance"]
    risk_percent = account["risk_percent"]

    risk_amount = balance * (risk_percent / 100)

    stop_distance = abs(entry - sl)

    if stop_distance <= 0:
        return None

    symbol = symbol.upper()

    # =============================
    # PIP / POINT VALUE
    # =============================

    if "XAU" in symbol:
        value_per_lot = 100      # 1$ hareket = 100$
        min_lot = 0.01

    elif "XAG" in symbol:
        value_per_lot = 500
        min_lot = 0.01

    elif "BTC" in symbol:
        value_per_lot = 1
        min_lot = 0.01

    elif "ETH" in symbol:
        value_per_lot = 1
        min_lot = 0.01

    elif any(x in symbol for x in ["US30","NAS100","SPX","GER40","UK100"]):
        value_per_lot = 1
        min_lot = 0.10

    else:
        # Forex
        value_per_lot = 100000
        min_lot = 0.01

    lot = risk_amount / (stop_distance * value_per_lot)

    if lot < min_lot:
        lot = min_lot

    lot = math.floor(lot * 100) / 100

    reward_amount = balance * (
        account["target_percent"] / 100
    )

    balance_after_sl = round(
        balance - risk_amount,
        2
    )

    balance_after_tp = round(
        balance + reward_amount,
        2
    )

    rr = (
    reward_amount / risk_amount
    if risk_amount > 0
    else 0
    )

    return {

        "balance": round(balance, 2),

        "lot": round(lot, 2),

        "risk_percent": account["risk_percent"],

        "target_percent": account["target_percent"],

        "risk_amount": round(risk_amount, 2),

        "reward_amount": round(reward_amount, 2),

        "balance_after_sl": balance_after_sl,

        "balance_after_tp": balance_after_tp,

        "sl_distance": round(stop_distance, 5),

        "rr": round(rr, 2)

    }
    
def get_current_balance():

    account = load_account()

    return account["balance"]
