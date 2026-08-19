"""Telegram message-size and partial-delivery production regressions."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import replace
from datetime import UTC, datetime
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs
from unittest.mock import patch

import telegram_engine
from market_analyst.app import _log_ai_status
from market_analyst.models import AnalysisReason, Decision, TradeAIReview, TradeAIVerdict
from market_analyst.reporting import render_telegram_analysis
from test_trade_plan_and_final_ai_review import _candidate
from test_final_ig_news_web_research import _research


class _Response:
    status = 200

    def __init__(self, payload: object = None):
        self.payload = {"ok": True} if payload is None else payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def getcode(self):
        return self.status

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def _enabled(monkeypatch) -> None:
    monkeypatch.setenv("V2_TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TG_BOT_TOKEN", "private-bot-token")
    monkeypatch.setenv("TG_CHAT_ID", "private-chat-id")


def _sent_text(request) -> str:
    return parse_qs(request.data.decode("utf-8"))["text"][0]


def test_short_message_uses_one_chunk(monkeypatch):
    _enabled(monkeypatch)
    sent = []

    def transport(request, **_kwargs):
        sent.append(_sent_text(request))
        return _Response()

    monkeypatch.setattr(telegram_engine, "urlopen", transport)
    result = telegram_engine.send_telegram_result("A" * 1000, symbol="EUR/NZD")
    assert result.success is True
    assert (result.chunks_total, result.chunks_sent, result.partial_delivery) == (1, 1, False)
    assert sent == ["A" * 1000]


def test_long_unicode_message_is_losslessly_split_below_safe_limit(monkeypatch):
    _enabled(monkeypatch)
    text = (("İşlem özeti 🚀\n" + "Türkçe açıklama 🟢 " * 25 + "\n") * 20)
    assert len(text) > 4096
    sent = []

    def transport(request, **_kwargs):
        sent.append(_sent_text(request))
        return _Response()

    monkeypatch.setattr(telegram_engine, "urlopen", transport)
    result = telegram_engine.send_telegram_result(text, symbol="EUR/NZD")
    assert result.success is True and result.chunks_total > 1
    assert "".join(sent) == text
    assert all(chunk and len(chunk) <= 3500 and len(chunk) < 4096 for chunk in sent)
    assert all(len(chunk.encode("utf-16-le")) // 2 <= 3500 for chunk in sent)


def test_realistic_actionable_message_is_compact_and_keeps_required_trade_summary():
    detail = (
        "Çoklu timeframe trend yapısı, teknik momentum, piyasa yapısı ve güncel risk "
        "kanıtları profesyonel işlem planı kapsamında birlikte değerlendirildi."
    )
    analysis = replace(
        _candidate(Decision.BUY),
        ai_review=TradeAIReview(
            TradeAIVerdict.APPROVE, 84,
            "Teknik plan ve seviyeler son kontrolde uygun bulundu.",
            "Deterministik BUY yönü sağlanan kanıtlarla tutarlı.",
            detail, detail, detail, detail, detail,
            ("Broker spreadi işlem öncesinde doğrulanmalı.",),
            True, True, "gpt-5", datetime(2026, 8, 19, 12, 0, tzinfo=UTC),
        ),
        reasons_for=tuple(
            AnalysisReason("technical", f"{detail} Destek {index}.", 10, "test")
            for index in range(10)
        ),
        reasons_against=tuple(
            AnalysisReason("risk", f"{detail} Risk {index}.", -5, "test")
            for index in range(8)
        ),
        waiting_conditions=tuple(f"{detail} Bekleme {index}." for index in range(6)),
        invalidation_conditions=tuple(f"{detail} Geçersizlik {index}." for index in range(6)),
        data_quality_notes=tuple(f"{detail} Veri {index}." for index in range(6)),
        web_research=_research(source_count=7),
    )
    message = render_telegram_analysis(analysis)
    chunks = telegram_engine.split_telegram_message(message)
    first_chunk = chunks[0]

    for expected in ("NAS100", "BUY", "Giriş", "SL", "TP1", "AI", "APPROVE"):
        assert expected in first_chunk
    assert "NEDEN ALIŞ?" in message and "🤖 AI KISA YORUM" in message
    for removed in (
        "KAYNAKLAR", "GÜNCEL ARAŞTIRMA", "VERİ / UYGULAMA",
        "RİSKLER / ÇELİŞKİLER", "GÜVEN DAĞILIMI", "ANA DESTEKLER", "ANA RİSKLER",
    ):
        assert removed not in message
    assert "http://" not in message and "https://" not in message
    comment = message.split("🤖 AI KISA YORUM", 1)[1].strip()
    assert 1 <= len([item for item in re.split(r"(?<=[.!?])\s+", comment) if item]) <= 3
    assert len(message) < telegram_engine.TELEGRAM_SAFE_CHUNK_CHARS
    assert all(len(chunk) <= telegram_engine.TELEGRAM_SAFE_CHUNK_CHARS for chunk in chunks)
    assert "".join(chunks) == message


def test_two_successful_chunks_confirm_overall_delivery(monkeypatch):
    _enabled(monkeypatch)
    responses = [_Response(), _Response()]
    monkeypatch.setattr(telegram_engine, "urlopen", lambda *_args, **_kwargs: responses.pop(0))
    result = telegram_engine.send_telegram_result("X" * 5000, symbol="EUR/NZD")
    assert result.success is True
    assert (result.chunks_total, result.chunks_sent, result.partial_delivery) == (2, 2, False)


def test_second_chunk_failure_reports_partial_delivery(monkeypatch):
    _enabled(monkeypatch)
    responses = [_Response(), _Response({"ok": False, "description": "Bad Request"})]
    monkeypatch.setattr(telegram_engine, "urlopen", lambda *_args, **_kwargs: responses.pop(0))
    result = telegram_engine.send_telegram_result("X" * 5000, symbol="EUR/NZD")
    assert result.success is False
    assert (result.chunks_total, result.chunks_sent, result.partial_delivery) == (2, 1, True)


def test_first_chunk_failure_is_not_partial_delivery(monkeypatch):
    _enabled(monkeypatch)
    transport = patch(
        "telegram_engine.urlopen", return_value=_Response({"ok": False}),
    )
    with transport as http:
        result = telegram_engine.send_telegram_result("X" * 5000, symbol="EUR/NZD")
    assert result.success is False
    assert (result.chunks_total, result.chunks_sent, result.partial_delivery) == (2, 0, False)
    assert http.call_count == 1


def test_http_400_logs_only_sanitized_json_description(monkeypatch, caplog):
    _enabled(monkeypatch)
    body = json.dumps({
        "ok": False,
        "description": "Bad Request: message is too long private-bot-token private-chat-id",
        "sensitive": "full response must not be logged",
    }).encode("utf-8")
    error = HTTPError(
        "https://api.telegram.org/botprivate-bot-token/sendMessage",
        400, "Bad Request", {}, BytesIO(body),
    )
    with caplog.at_level(logging.INFO), patch("telegram_engine.urlopen", side_effect=error):
        result = telegram_engine.send_telegram_result("message", symbol="EUR/NZD")
    output = "\n".join(record.getMessage() for record in caplog.records)
    assert result.success is False and result.http_status == 400
    assert result.description == "Bad Request: message is too long [REDACTED] [REDACTED]"
    assert 'description="Bad Request: message is too long [REDACTED] [REDACTED]"' in output
    assert "private-bot-token" not in output and "private-chat-id" not in output
    assert "full response must not be logged" not in output


def test_startup_telemetry_reports_production_budget_env_without_changing_defaults(
    monkeypatch, caplog,
):
    values = {
        "OPENAI_MAX_CALLS_PER_DAY": "10",
        "OPENAI_MAX_INPUT_TOKENS_PER_DAY": "300000",
        "OPENAI_MAX_OUTPUT_TOKENS_PER_DAY": "60000",
        "OPENAI_NEWS_ESTIMATED_INPUT_RESERVE": "5000",
        "OPENAI_WEB_ESTIMATED_INPUT_RESERVE": "20000",
        "OPENAI_TRADE_ESTIMATED_INPUT_RESERVE": "15000",
        "NEWS_AI_MODEL": "gpt-5-mini",
        "OPENAI_WEB_RESEARCH_MODEL": "gpt-5-mini",
        "OPENAI_TRADE_REVIEW_MODEL": "gpt-5",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    with caplog.at_level(logging.INFO):
        _log_ai_status()
    guardrail = next(
        record.getMessage() for record in caplog.records
        if record.getMessage().startswith("OPENAI_GUARDRAILS")
    )
    assert "max_calls_per_day=10" in guardrail
    assert "max_input_tokens_per_day=300000" in guardrail
    assert "max_output_tokens_per_day=60000" in guardrail
    assert "news_input_reserve=5000" in guardrail
    assert "web_input_reserve=20000" in guardrail
    assert "trade_input_reserve=15000" in guardrail
    assert "news_model=gpt-5-mini" in guardrail
    assert "web_model=gpt-5-mini" in guardrail
    assert "trade_model=gpt-5" in guardrail
