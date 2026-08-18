"""Narrow NEWS_AI, IG historical-circuit and scan single-flight regressions."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from market_analyst import app
from market_analyst.ig_provider import IGMarket, IGMarketDataProvider, IGUnavailable
from market_analyst.market_data import TwelveDataV2Provider
from market_analyst.models import Timeframe
from market_analyst.news_macro import OpenAISemanticInterpreter, SourceArticle
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.semantic_news_cache import PersistentSemanticNewsCache, article_id
from market_analyst.yfinance_provider import YFinanceProvider
from test_provider_freshness_recovery import IG_ENV, _AllowanceTransport


def test_news_batch_uses_current_responses_object_schema_and_stable_ids():
    articles = tuple(_article(index) for index in range(4))
    responses = _StrictBatchResponses()
    interpreter = OpenAISemanticInterpreter(
        "key", model="gpt-5-mini", client=SimpleNamespace(responses=responses),
    )
    with TemporaryDirectory() as directory:
        result = PersistentSemanticNewsCache(
            Path(directory) / "state.db", interpreter, ("XAU/USD", "DXY"),
        ).interpret(articles)

    assert responses.call_count == 1
    assert result.metrics.articles_analyzed == 4
    assert result.metrics.articles_failed == 0
    assert result.metrics.successful_calls == 1
    assert result.metrics.failed_calls == 0
    assert tuple(item.article for item in result.assessments) == articles
    assert (result.metrics.input_tokens, result.metrics.cached_input_tokens, result.metrics.output_tokens) == (111, 11, 22)


def test_news_batch_400_is_failed_not_cached_and_logs_sanitized_error(caplog):
    articles = tuple(_article(index) for index in range(4))
    responses = _BadRequestResponses()
    interpreter = OpenAISemanticInterpreter(
        "super-secret-key", model="gpt-5-mini",
        client=SimpleNamespace(responses=responses),
    )
    with TemporaryDirectory() as directory, caplog.at_level(
        logging.INFO, logger="market_analyst.news_ai",
    ):
        database = Path(directory) / "state.db"
        result = PersistentSemanticNewsCache(
            database, interpreter, ("XAU/USD",),
        ).interpret(articles)
        with closing(sqlite3.connect(database)) as connection:
            cached_rows = connection.execute(
                "SELECT COUNT(*) FROM semantic_news_cache",
            ).fetchone()[0]

    assert result.metrics.openai_calls == 1
    assert result.metrics.articles_analyzed == 0
    assert result.metrics.articles_failed == 4
    assert result.metrics.successful_calls == 0
    assert result.metrics.failed_calls == 1
    assert cached_rows == 0
    assert result.metrics.input_tokens is None
    assert "NEWS_AI_ERROR | model=gpt-5-mini | http_status=400" in caplog.text
    assert "error_type=invalid_request_error" in caplog.text
    assert "error_code=invalid_json_schema" in caplog.text
    assert "error_param=text.format.schema" in caplog.text
    assert "request_id=req_safe_123" in caplog.text
    assert "super-secret-key" not in caplog.text
    assert "sk-production-secret" not in caplog.text


@pytest.mark.parametrize("bad_ids", ("missing", "duplicate", "unexpected"))
def test_news_batch_rejects_non_bijective_article_ids_without_partial_cache(bad_ids):
    articles = tuple(_article(index) for index in range(4))
    responses = _StrictBatchResponses(bad_ids=bad_ids)
    interpreter = OpenAISemanticInterpreter(
        "key", client=SimpleNamespace(responses=responses),
    )
    with TemporaryDirectory() as directory:
        database = Path(directory) / "state.db"
        result = PersistentSemanticNewsCache(
            database, interpreter, ("XAU/USD",),
        ).interpret(articles)
        with closing(sqlite3.connect(database)) as connection:
            cached_rows = connection.execute(
                "SELECT COUNT(*) FROM semantic_news_cache",
            ).fetchone()[0]
    assert result.metrics.articles_analyzed == 0
    assert result.metrics.articles_failed == 4
    assert cached_rows == 0


def test_successful_news_batch_is_fully_cached_on_next_scan():
    articles = tuple(_article(index) for index in range(4))
    responses = _StrictBatchResponses()
    interpreter = OpenAISemanticInterpreter(
        "key", client=SimpleNamespace(responses=responses),
    )
    with TemporaryDirectory() as directory:
        cache = PersistentSemanticNewsCache(
            Path(directory) / "state.db", interpreter, ("XAU/USD",),
        )
        cache.interpret(articles)
        second = cache.interpret(articles)
    assert second.metrics.openai_calls == 0
    assert second.metrics.cache_hits == 4
    assert second.metrics.articles_failed == 0
    assert responses.call_count == 1


def test_ig_allowance_circuit_is_shared_across_provider_instances_and_timeframes():
    first_transport = _AllowanceTransport()
    second_transport = _AllowanceTransport()
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        **IG_ENV, "IG_HISTORICAL_CIRCUIT_SECONDS": "1800",
    }):
        cache_path = Path(directory) / "ig.db"
        first = IGMarketDataProvider(cache_path=cache_path, transport=first_transport)
        second = IGMarketDataProvider(cache_path=cache_path, transport=second_transport)
        first._markets["BRENT"] = IGMarket("BRENT", "Brent", "EPIC.BRENT", "UKOIL")
        second._markets["XAU/USD"] = IGMarket("XAU/USD", "Spot Gold", "EPIC.GOLD", "XAUUSD")
        with pytest.raises(IGUnavailable):
            first.get_completed_candles("BRENT", Timeframe.H1, 1)
        with pytest.raises(IGUnavailable):
            second.get_completed_candles("XAU/USD", Timeframe.M15, 1)

    assert first_transport.price_calls == 1
    assert second_transport.price_calls == 0
    assert second.scan_metrics()["historical_skips"] == 1
    assert second._historical_circuit_reason == "ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED"


def test_ig_circuit_and_known_td_plan_restriction_go_directly_to_yahoo():
    transport = _AllowanceTransport()
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        **IG_ENV, "IG_HISTORICAL_CIRCUIT_SECONDS": "1800",
        "TWELVEDATA_REQUEST_DELAY_SEC": "10",
    }):
        root = Path(directory)
        ig = IGMarketDataProvider(cache_path=root / "ig.db", transport=transport)
        ig._markets["BRENT"] = IGMarket("BRENT", "Brent", "EPIC.BRENT", "UKOIL")
        ig._markets["XAG/USD"] = IGMarket("XAG/USD", "Spot Silver", "EPIC.SILVER", "XAGUSD")
        with pytest.raises(IGUnavailable):
            ig.get_completed_candles("BRENT", Timeframe.H1, 1)
        twelve = TwelveDataV2Provider("key", cache_path=root / "td.db")
        twelve._open_plan_restriction("XAG/USD")
        yahoo = YFinanceProvider(cache_path=root / "yf.db")
        yahoo.get_completed_candles = Mock(return_value=("yahoo-candle",))
        router = HybridMarketDataProvider(twelve, yahoo, ig)
        result = router.get_completed_candles("XAG/USD", Timeframe.M5, 1)
        metrics = router.scan_metrics()

    assert result == ("yahoo-candle",)
    assert transport.price_calls == 1
    assert twelve.scan_metrics()["http_requests"] == 0
    assert metrics["ig_fallback_twelvedata"] == 0
    assert metrics["ig_fallback_yfinance"] == 1
    yahoo.get_completed_candles.assert_called_once_with("XAG/USD", Timeframe.M5, 1)


def test_scan_single_flight_skips_concurrent_second_full_scan(caplog):
    entered = threading.Event()
    release = threading.Event()

    def blocking_scan(**_kwargs):
        entered.set()
        assert release.wait(5)
        return app._empty_scan_counts()

    with patch("market_analyst.app._scan_once_impl", side_effect=blocking_scan) as implementation, \
         caplog.at_level(logging.INFO, logger="market_analyst"):
        worker = threading.Thread(target=app.scan_once)
        worker.start()
        assert entered.wait(5)
        skipped = app.scan_once()
        release.set()
        worker.join(5)

    assert not worker.is_alive()
    assert implementation.call_count == 1
    assert skipped == app._empty_scan_counts()
    assert "SCAN_SKIPPED |" in caplog.text
    assert "reason=PREVIOUS_SCAN_STILL_RUNNING" in caplog.text


def test_runtime_instance_is_stable_and_started_scan_ids_increase(caplog):
    with patch(
        "market_analyst.app._scan_once_impl", return_value=app._empty_scan_counts(),
    ), caplog.at_level(logging.INFO, logger="market_analyst"):
        app.scan_once()
        app.scan_once()

    starts = [record.getMessage() for record in caplog.records if record.getMessage().startswith("SCAN_START |")]
    assert len(starts) == 2
    instance_ids = [_field(line, "instance_id") for line in starts]
    scan_ids = [int(_field(line, "scan_id")) for line in starts]
    assert instance_ids == [app._RUNTIME_INSTANCE_ID, app._RUNTIME_INSTANCE_ID]
    assert scan_ids[1] == scan_ids[0] + 1


def _article(index: int) -> SourceArticle:
    return SourceArticle(
        f"Federal Reserve policy update {index}", "Macro Wire",
        f"https://example.com/news/{index}", datetime(2026, 8, 18, 10, tzinfo=UTC),
        "The central bank published an inflation and interest-rate update.",
    )


class _StrictBatchResponses:
    def __init__(self, *, bad_ids: str | None = None) -> None:
        self.bad_ids = bad_ids
        self.call_count = 0

    def create(self, **kwargs):
        self.call_count += 1
        assert kwargs["model"] == "gpt-5-mini"
        assert "response_format" not in kwargs
        output_format = kwargs["text"]["format"]
        assert output_format["type"] == "json_schema"
        assert output_format["strict"] is True
        schema = output_format["schema"]
        assert schema["type"] == "object"
        assert schema["required"] == ["articles"]
        assert schema["additionalProperties"] is False
        item_schema = schema["properties"]["articles"]["items"]
        assert item_schema["additionalProperties"] is False
        assert set(item_schema["required"]) == set(item_schema["properties"])
        payload = json.loads(kwargs["input"].split("ARTICLES_JSON:\n", 1)[1])
        returned = [_assessment(item["article_id"]) for item in reversed(payload)]
        if self.bad_ids == "missing":
            returned.pop()
        elif self.bad_ids == "duplicate":
            returned[-1]["article_id"] = returned[0]["article_id"]
        elif self.bad_ids == "unexpected":
            returned[-1]["article_id"] = "not-in-the-request"
        return SimpleNamespace(
            output_text=json.dumps({"articles": returned}, ensure_ascii=False),
            usage=SimpleNamespace(
                input_tokens=111, output_tokens=22,
                input_tokens_details=SimpleNamespace(cached_tokens=11),
            ),
        )


class _FakeBadRequest(Exception):
    status_code = 400
    type = "invalid_request_error"
    code = "invalid_json_schema"
    param = "text.format.schema"
    request_id = "req_safe_123"
    body = {
        "message": "Schema root must be object; leaked token sk-production-secret",
        "type": "invalid_request_error",
        "code": "invalid_json_schema",
        "param": "text.format.schema",
    }


class _BadRequestResponses:
    def create(self, **_kwargs):
        raise _FakeBadRequest("request rejected")


def _assessment(identifier: str) -> dict[str, object]:
    return {
        "article_id": identifier,
        "event_type": "central_bank",
        "summary": "Merkez bankası gelişmesi değerlendirildi.",
        "confidence": 80,
        "impacts": [{
            "asset": "XAU/USD", "direction": "neutral", "strength": 20,
            "rationale": "Yön etkisi ek veri gerektiriyor.",
        }],
    }


def _field(line: str, name: str) -> str:
    for part in line.split("|"):
        key, separator, value = part.strip().partition("=")
        if separator and key == name:
            return value
    raise AssertionError(f"{name} missing from {line}")
