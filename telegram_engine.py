import requests

from config import TG_BOT_TOKEN, TG_CHAT_ID
from utils import format_price, log


def send_telegram(text: str):
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"

    payload = {
        "chat_id": TG_CHAT_ID,
        "text": text
    }

    try:
        r = requests.post(url, data=payload, timeout=15)

        if r.status_code != 200:
            log(f"Telegram hata {r.status_code}: {r.text}")

    except Exception as e:
        log(f"Telegram gönderim hatası: {e}")


def build_message(signal):

    reasons = ", ".join(signal["reasons"][:5])

    news_bias = signal.get("news_bias", 0)
    news_notes = ", ".join(signal.get("news_notes", [])[:3])

    if news_notes:
        extra_news = (
            f"\nHaber Rejimi: {news_notes}"
            f"\nNews Bias: {news_bias}"
        )
    else:
        extra_news = (
            f"\nNews Bias: {news_bias}"
        )

    score_display = min(signal["score"], 100)

    return (
        f"✅ Güçlü setup\n\n"
        f"Parite: {signal['symbol']}\n"
        f"Yön: {signal['direction']}\n"
        f"Entry: {format_price(signal['price'])}\n"
        f"SL: {format_price(signal['sl'])}\n"
        f"TP: {format_price(signal['tp'])}\n"
        f"RSI: {signal['rsi']:.2f}\n"
        f"ATR%: {(signal['atr_ratio'] * 100):.2f}\n"
        f"Market: {signal.get('regime','?')}\n"
        f"Skor: {score_display}\n"
        f"Neden: {reasons}"
        f"{extra_news}"
    )
