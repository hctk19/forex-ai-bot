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

        r = requests.post(
            url,
            data=payload,
            timeout=15
        )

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

    news_comment = signal.get(
        "news_comment",
        "-"
    )

    risk_score = signal.get(
        "risk_score",
        0
    )

    confidence = min(
        signal.get("confidence", signal["score"]),
        100
    )

    score_display = min(signal["score"], 100)

    direction_icon = (
        "🟢"
        if signal["direction"] == "BUY"
        else "🔴"
    )

    return (

        f"{direction_icon} {signal['direction']} | {signal['symbol']}\n"

        f"━━━━━━━━━━━━━━━━━━\n\n"

        f"📍 Entry\n"
        f"{format_price(signal['price'])}\n\n"

        f"🛑 Stop Loss\n"
        f"{format_price(signal['sl'])}\n\n"

        f"🎯 TP1 ({signal['close_percent']}%)\n"
        f"{format_price(signal['tp1'])}\n\n"

        f"🎯 TP2\n"
        f"{format_price(signal['tp2'])}\n\n"

        f"🔒 Break Even\n"
        f"{'Aktif' if signal['break_even'] else 'Pasif'}\n\n"

        f"📈 Trailing Stop\n"
        f"{'Aktif' if signal['trailing'] else 'Pasif'}\n\n"

        f"━━━━━━━━━━━━━━━━━━\n\n"

        f"📦 Lot : {signal['lot']:.2f}\n"
        f"📉 Risk : ${signal['risk_amount']:.2f}\n"
        f"📈 Hedef : ${signal['reward_amount']:.2f}\n"
        f"⚖️ RR : {signal['rr']:.2f}\n\n"

        f"━━━━━━━━━━━━━━━━━━\n\n"

        f"📊 Güven : {score_display}%\n"
        f"📈 Market : {signal.get('regime', '?')}\n"
        f"📉 RSI : {signal['rsi']:.2f}\n"
        f"📏 ATR : {(signal['atr_ratio'] * 100):.2f}%\n"
        f"📰 News Bias : {news_bias}\n"

        + (
            f"🗞 Haber : {news_notes}\n\n"
            if news_notes else "\n"
        )

        + "━━━━━━━━━━━━━━━━━━\n\n"

        + reasons

        + "\n\n━━━━━━━━━━━━━━━━━━\n\n"

        + f"📰 Haber Yorumu\n{news_comment}\n\n"

        + f"⚠️ Risk : {risk_score}/10\n"

        + f"🎯 AI Güveni : {confidence}%"

        + (

            "\n\n━━━━━━━━━━━━━━━━━━\n\n"

            + "🤖 GPT ANALİZİ\n\n"

            + f"🎯 Güven : {int(signal['gpt'].get('confidence', 0) * 100)}%\n\n"

            + "💪 Güçlü Yönler\n"

            + "\n".join(
                f"• {x}"
                for x in signal["gpt"].get("strengths", [])
            )

            + "\n\n⚠️ Riskler\n"

            + "\n".join(
                f"• {x}"
                for x in signal["gpt"].get("risks", [])
            )

            + "\n\n💬 Özet\n"

            + signal["gpt"].get(
                "summary",
                "-"
            )

            if signal.get("gpt")

            else ""

        )

    )
