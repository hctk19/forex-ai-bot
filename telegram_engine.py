import json
import logging
import os
import socket
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from utils import format_price


LOG = logging.getLogger("market_analyst.telegram")


@dataclass(frozen=True)
class TelegramDeliveryResult:
    success: bool
    http_status: int | None = None
    error_type: str | None = None


def send_telegram(text: str) -> bool:
    """Return True only after Telegram explicitly confirms delivery."""
    return send_telegram_result(text).success


def send_telegram_result(text: str) -> TelegramDeliveryResult:
    """Return delivery metadata without exposing token, chat id or response body."""
    if os.getenv("V2_TELEGRAM_ENABLED", "false").lower() != "true":
        LOG.info("TELEGRAM_DELIVERY | result=SKIPPED | reason=DISABLED")
        return TelegramDeliveryResult(False, error_type="DISABLED")
    token = os.getenv("TG_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        reason = "TOKEN_MISSING" if not token else "CHAT_ID_MISSING"
        LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=%s", reason)
        return TelegramDeliveryResult(False, error_type=reason)
    timeout = max(1.0, float(os.getenv("TELEGRAM_HTTP_TIMEOUT_SEC", "15")))
    try:
        request = Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=urlencode({"chat_id": chat_id, "text": text}).encode("utf-8"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urlopen(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            body = response.read()
        if status != 200:
            LOG.warning(
                "TELEGRAM_DELIVERY | result=FAILED | reason=HTTP_STATUS | status=%s",
                status,
            )
            return TelegramDeliveryResult(False, int(status), "HTTP_STATUS")
        try:
            payload = json.loads(body)
        except (TypeError, ValueError, json.JSONDecodeError):
            LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=INVALID_JSON")
            return TelegramDeliveryResult(False, int(status), "INVALID_JSON")
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=API_OK_FALSE")
            return TelegramDeliveryResult(False, int(status), "API_OK_FALSE")
        return TelegramDeliveryResult(True, int(status), None)
    except HTTPError as exc:
        LOG.warning(
            "TELEGRAM_DELIVERY | result=FAILED | reason=HTTP_STATUS | status=%s",
            exc.code,
        )
        return TelegramDeliveryResult(False, exc.code, "HTTP_STATUS")
    except (TimeoutError, socket.timeout):
        LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=TIMEOUT")
        return TelegramDeliveryResult(False, error_type="TIMEOUT")
    except URLError:
        LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=CONNECTION_ERROR")
        return TelegramDeliveryResult(False, error_type="CONNECTION_ERROR")
    except Exception:
        LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=UNEXPECTED_ERROR")
        return TelegramDeliveryResult(False, error_type="UNEXPECTED_ERROR")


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
