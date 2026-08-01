import json
import os

BALANCE_FILE = "balance.json"


def load_account():

    if not os.path.exists(BALANCE_FILE):

        account = {
            "balance": 300,
            "risk_percent": 8,
            "target_percent": 15
        }

        save_account(account)

        return account

    with open(BALANCE_FILE, "r") as f:
        return json.load(f)


def save_account(account):

    with open(BALANCE_FILE, "w") as f:
        json.dump(account, f, indent=4)

def account_balance():

    return load_account()["balance"]


def risk_percent():

    return load_account()["risk_percent"]


def target_percent():

    return load_account()["target_percent"]
def update_balance_after_trade(result):

    account = load_account()

    balance = account["balance"]

    if result == "TP":

        balance *= (
            1 +
            account["target_percent"] / 100
        )

    elif result == "SL":

        balance *= (
            1 -
            account["risk_percent"] / 100
        )

    account["balance"] = round(balance, 2)

    save_account(account)

    return balance
