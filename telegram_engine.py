from money_manager import update_balance_after_trade
import requests

from config import TG_BOT_TOKEN, TG_CHAT_ID
from utils import format_price


def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"

    payload = {
        "chat_id": TG_CHAT_ID,
        "text": text
    }

    try:
        r = requests.post(url, data=payload, timeout=15)

        if r.status_code != 200:
            print(f"Telegram hata {r.status_code}: {r.text}")

    except Exception as e:
        print(f"Telegram gönderim hatası: {e}")


def build_message(signal):

    reasons = "\n".join(
        f"✔ {r}" for r in signal["reasons"][:5]
    )

    news_bias = signal.get("news_bias", 0)
    news_notes = ", ".join(signal.get("news_notes", [])[:3])

    money = signal.get("money", {})

    score_display = min(signal["score"], 100)

    return (
        f"🟢 {signal['direction']} | {signal['symbol']}\n"
        f"━━━━━━━━━━━━━━━━━━\n\n"

        f"📍 Entry\n"
        f"{format_price(signal['price'])}\n\n"

        f"🛑 Stop Loss\n"
        f"{format_price(signal['sl'])}\n\n"

        f"🎯 Take Profit\n"
        f"{format_price(signal['tp'])}\n\n"

        f"━━━━━━━━━━━━━━━━━━\n\n"

        f"💰 Bakiye : {money.get('balance',0):.2f}$\n"
        f"📦 Lot : {money.get('lot',0)}\n"
        f"📉 Risk : {money.get('risk_amount',0):.2f}$\n"
        f"📈 Hedef : {money.get('reward_amount',0):.2f}$\n"
        f"⚖️ RR : {money.get('rr',0)}\n\n"

        f"💵 TP Sonrası : {money.get('balance_after_tp',0):.2f}$\n"
        f"💵 SL Sonrası : {money.get('balance_after_sl',0):.2f}$\n\n"

        f"━━━━━━━━━━━━━━━━━━\n\n"

        f"📊 Güven : {score_display}%\n"
        f"📈 Market : {signal.get('regime','?')}\n"
        f"📉 RSI : {signal['rsi']:.2f}\n"
        f"📏 ATR : {(signal['atr_ratio']*100):.2f}%\n"
        f"📰 News Bias : {news_bias}\n"

        + (
            f"🗞 Haber : {news_notes}\n\n"
            if news_notes else "\n"
        )

        + "━━━━━━━━━━━━━━━━━━\n\n"

        + reasons
    )
