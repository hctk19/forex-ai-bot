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
TELEGRAM_SAFE_CHUNK_CHARS = 3500


@dataclass(frozen=True)
class TelegramDeliveryResult:
    success: bool
    http_status: int | None = None
    error_type: str | None = None
    chunks_total: int = 0
    chunks_sent: int = 0
    partial_delivery: bool = False
    description: str | None = None


def send_telegram(text: str) -> bool:
    """Return True only after Telegram explicitly confirms delivery."""
    return send_telegram_result(text).success


def send_telegram_result(text: str, *, symbol: str = "UNKNOWN") -> TelegramDeliveryResult:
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
    chunks = split_telegram_message(text)
    LOG.info(
        "TELEGRAM_MESSAGE | symbol=%s | chars=%s | chunks=%s",
        symbol, len(text), len(chunks),
    )
    if not chunks:
        LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=EMPTY_MESSAGE")
        return TelegramDeliveryResult(False, error_type="EMPTY_MESSAGE")

    chunks_sent = 0
    last_result = TelegramDeliveryResult(False, error_type="DELIVERY_NOT_ATTEMPTED")
    for index, chunk in enumerate(chunks, start=1):
        last_result = _send_telegram_chunk(chunk, token, chat_id, timeout)
        if last_result.success:
            chunks_sent += 1
        LOG.info(
            "TELEGRAM_CHUNK_RESULT | symbol=%s | chunk=%s/%s | success=%s | http_status=%s",
            symbol, index, len(chunks), str(last_result.success).lower(),
            last_result.http_status if last_result.http_status is not None else "unknown",
        )
        if not last_result.success:
            break

    success = chunks_sent == len(chunks)
    return TelegramDeliveryResult(
        success=success,
        http_status=last_result.http_status,
        error_type=None if success else last_result.error_type,
        chunks_total=len(chunks),
        chunks_sent=chunks_sent,
        partial_delivery=not success and chunks_sent > 0,
        description=None if success else last_result.description,
    )


def split_telegram_message(
    text: str, *, max_chars: int = TELEGRAM_SAFE_CHUNK_CHARS,
) -> tuple[str, ...]:
    """Split without losing Unicode text, preferring newline then whitespace boundaries."""
    if not text:
        return ()
    limit = min(4095, max(1, int(max_chars)))
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = _utf16_safe_end(text, start, limit)
        if end < len(text):
            window = text[start:end]
            newline = window.rfind("\n")
            if newline >= 0 and window[:newline + 1].strip():
                end = start + newline + 1
            else:
                whitespace = next(
                    (position for position in range(len(window) - 1, -1, -1)
                     if window[position].isspace() and window[:position + 1].strip()),
                    -1,
                )
                if whitespace >= 0:
                    end = start + whitespace + 1
        chunk = text[start:end]
        if chunk:
            chunks.append(chunk)
        start = end
    return tuple(chunks)


def _utf16_safe_end(text: str, start: int, limit: int) -> int:
    units = 0
    end = start
    while end < len(text):
        character_units = 2 if ord(text[end]) > 0xFFFF else 1
        if units + character_units > limit:
            break
        units += character_units
        end += 1
    return end if end > start else start + 1


def _send_telegram_chunk(
    text: str, token: str, chat_id: str, timeout: float,
) -> TelegramDeliveryResult:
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
            description = _safe_telegram_description(body, (token, chat_id))
            _log_delivery_failure(int(status), "HTTP_STATUS", description)
            return TelegramDeliveryResult(
                False, int(status), "HTTP_STATUS", description=description,
            )
        try:
            payload = json.loads(body)
        except (TypeError, ValueError, json.JSONDecodeError):
            LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=INVALID_JSON")
            return TelegramDeliveryResult(False, int(status), "INVALID_JSON")
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            description = _safe_description_value(
                payload.get("description") if isinstance(payload, dict) else None,
                (token, chat_id),
            )
            _log_delivery_failure(int(status), "API_OK_FALSE", description)
            return TelegramDeliveryResult(
                False, int(status), "API_OK_FALSE", description=description,
            )
        return TelegramDeliveryResult(True, int(status), None, 1, 1)
    except HTTPError as exc:
        description = _safe_telegram_description(
            _read_http_error_body(exc), (token, chat_id),
        )
        _log_delivery_failure(exc.code, "HTTP_STATUS", description)
        return TelegramDeliveryResult(
            False, exc.code, "HTTP_STATUS", description=description,
        )
    except (TimeoutError, socket.timeout):
        LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=TIMEOUT")
        return TelegramDeliveryResult(False, error_type="TIMEOUT")
    except URLError:
        LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=CONNECTION_ERROR")
        return TelegramDeliveryResult(False, error_type="CONNECTION_ERROR")
    except Exception:
        LOG.warning("TELEGRAM_DELIVERY | result=FAILED | reason=UNEXPECTED_ERROR")
        return TelegramDeliveryResult(False, error_type="UNEXPECTED_ERROR")


def _read_http_error_body(exc: HTTPError) -> bytes:
    try:
        return exc.read()
    except Exception:
        return b""


def _safe_telegram_description(body: object, secrets: tuple[str, ...]) -> str | None:
    try:
        payload = json.loads(bytes(body).decode("utf-8", errors="replace"))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    return _safe_description_value(payload.get("description"), secrets)


def _safe_description_value(value: object, secrets: tuple[str, ...]) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    description = " ".join(value.split()).replace('"', "'")
    for secret in secrets:
        if secret:
            description = description.replace(secret, "[REDACTED]")
    return description[:300]


def _log_delivery_failure(
    status: int, error_type: str, description: str | None,
) -> None:
    if description:
        LOG.warning(
            'TELEGRAM_DELIVERY | result=FAILED | status=%s | description="%s"',
            status, description,
        )
        return
    LOG.warning(
        "TELEGRAM_DELIVERY | result=FAILED | reason=%s | status=%s",
        error_type, status,
    )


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
