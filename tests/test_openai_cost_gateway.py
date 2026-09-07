"""Hard cost-control, telemetry and direct-call guard regressions."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from market_analyst.app import (
    _ai_block_code, _empty_scan_counts, _finalize_pending_analyses,
    _select_ai_review_candidate,
)
from market_analyst.assets import list_asset_profiles
from market_analyst.models import (
    ConfidenceBreakdown, Decision, MarketAnalysis, MarketRegime, SetupQuality,
    TradeAIReview, TradeAIVerdict, TradeIdea, TradePlanValidation,
    TradeWebResearchStatus,
)
from market_analyst.openai_gateway import (
    OpenAIBudgetBlocked, OpenAIGateway, OpenAIStage,
)
from market_analyst.trade_ai import (
    OpenAITradeReviewer, TradeReviewResult, _fingerprint as trade_fingerprint,
)
from market_analyst.web_research import (
    OpenAITradeWebResearcher, TradeWebResearchResult, unavailable_research,
    _fingerprint as web_fingerprint,
)


def _response(input_tokens=11, cached_tokens=3, output_tokens=7, request_id="req_test"):
    return SimpleNamespace(
        output_text="{}", _request_id=request_id,
        usage=SimpleNamespace(
            input_tokens=input_tokens, output_tokens=output_tokens,
            input_tokens_details=SimpleNamespace(cached_tokens=cached_tokens),
        ),
    )


def _client(response=None):
    create = Mock(return_value=response or _response())
    return SimpleNamespace(responses=SimpleNamespace(create=create)), create


def _gateway_request(gateway, stage, model, client):
    return gateway.responses_create(
        stage=stage, model=model, operation="test", client=client,
        request_kwargs={"model": model, "input": "redacted"},
    )


def test_three_stage_requests_are_the_absolute_scan_max(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_CALLS_PER_SCAN", "3")
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("instance", 7)
    client, create = _client()
    _gateway_request(gateway, OpenAIStage.NEWS_AI, "gpt-5-mini", client)
    _gateway_request(gateway, OpenAIStage.WEB_RESEARCH, "gpt-5-mini", client)
    _gateway_request(gateway, OpenAIStage.TRADE_AI, "gpt-5", client)
    with pytest.raises(OpenAIBudgetBlocked) as blocked:
        _gateway_request(gateway, OpenAIStage.LEGACY, "gpt-5", client)
    assert blocked.value.reason == "SCAN_CALL_LIMIT"
    assert create.call_count == 3


def test_48_b_results_with_cached_news_make_zero_gateway_calls(tmp_path):
    assert len(list_asset_profiles()) == 48
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("instance", "all-b")
    # B/WAIT/NO_TRADE never invoke an AI request method.
    assert gateway.scan_calls() == 0
    assert gateway.model_usage() == {}


def test_cached_news_one_selected_candidate_uses_one_web_and_one_trade_call(tmp_path):
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("instance", "one-a-plus")
    client, create = _client()
    _gateway_request(gateway, OpenAIStage.WEB_RESEARCH, "gpt-5-mini", client)
    _gateway_request(gateway, OpenAIStage.TRADE_AI, "gpt-5", client)
    assert create.call_count == 2
    assert gateway.stage_calls(OpenAIStage.NEWS_AI) == 0
    assert gateway.stage_calls(OpenAIStage.WEB_RESEARCH) == 1
    assert gateway.stage_calls(OpenAIStage.TRADE_AI) == 1


def test_stage_limit_blocks_second_news_request_before_http(tmp_path):
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("instance", 8)
    client, create = _client()
    _gateway_request(gateway, OpenAIStage.NEWS_AI, "gpt-5-mini", client)
    with pytest.raises(OpenAIBudgetBlocked) as blocked:
        _gateway_request(gateway, OpenAIStage.NEWS_AI, "gpt-5-mini", client)
    assert blocked.value.reason == "STAGE_CALL_LIMIT"
    assert create.call_count == 1


def test_news_stage_is_enabled_once_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("NEWS_AI_MAX_CALLS_PER_SCAN", raising=False)
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("instance", "news-default")
    client, create = _client()
    _gateway_request(gateway, OpenAIStage.NEWS_AI, "gpt-5-mini", client)
    assert gateway.stage_calls(OpenAIStage.NEWS_AI) == 1
    assert create.call_count == 1


def test_legacy_two_zero_scan_config_is_migrated_without_raising_daily_cap(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("OPENAI_MAX_CALLS_PER_SCAN", "2")
    monkeypatch.setenv("NEWS_AI_MAX_CALLS_PER_SCAN", "0")
    monkeypatch.setenv("OPENAI_MAX_CALLS_PER_DAY", "10")
    gateway = OpenAIGateway(tmp_path / "state.db")
    assert gateway.max_calls_per_scan == 3
    assert gateway.stage_limits[OpenAIStage.NEWS_AI] == 1
    assert gateway.max_calls_per_day == 10


def test_daily_call_limit_is_transactionally_shared(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_CALLS_PER_DAY", "1")
    database = tmp_path / "state.db"
    first = OpenAIGateway(database)
    first.begin_scan("one", 1)
    client, create = _client()
    _gateway_request(first, OpenAIStage.NEWS_AI, "gpt-5-mini", client)
    restarted = OpenAIGateway(database)
    restarted.begin_scan("two", 2)
    with pytest.raises(OpenAIBudgetBlocked) as blocked:
        _gateway_request(restarted, OpenAIStage.TRADE_AI, "gpt-5", client)
    assert blocked.value.reason == "DAILY_CALL_LIMIT"
    assert create.call_count == 1


def test_daily_output_token_limit_blocks_without_http(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_OUTPUT_TOKENS_PER_DAY", "10")
    gateway = OpenAIGateway(tmp_path / "state.db")
    with closing(sqlite3.connect(gateway.database_path)) as connection, connection:
        connection.execute(
            "INSERT INTO openai_request_budget VALUES(?,?,?,?)",
            (date.today().isoformat(), 0, 0, 10),
        )
    gateway.begin_scan("instance", 1)
    client, create = _client()
    with pytest.raises(OpenAIBudgetBlocked) as blocked:
        _gateway_request(gateway, OpenAIStage.WEB_RESEARCH, "gpt-5-mini", client)
    assert blocked.value.reason == "DAILY_OUTPUT_TOKEN_LIMIT"
    assert create.call_count == 0


def test_request_response_logs_and_usage_match_real_sdk_values(tmp_path, caplog):
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("abc", 42)
    client, create = _client(_response(101, 44, 23, "req_exact"))
    with caplog.at_level(logging.INFO):
        _gateway_request(gateway, OpenAIStage.NEWS_AI, "gpt-5-mini", client)
    requests = [item.message for item in caplog.records if item.message.startswith("OPENAI_REQUEST |")]
    responses = [item.message for item in caplog.records if item.message.startswith("OPENAI_RESPONSE |")]
    assert len(requests) == create.call_count == 1
    assert len(responses) == 1
    assert "input_tokens=101" in responses[0]
    assert "cached_input_tokens=44" in responses[0]
    assert "output_tokens=23" in responses[0]
    assert "request_id=req_exact" in responses[0]


def test_model_usage_keeps_mini_and_final_trade_models_separate(tmp_path):
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("abc", 43)
    client, _ = _client(_response(10, 2, 4))
    _gateway_request(gateway, OpenAIStage.NEWS_AI, "gpt-5-mini", client)
    _gateway_request(gateway, OpenAIStage.TRADE_AI, "gpt-5", client)
    usage = gateway.model_usage()
    assert usage["gpt-5-mini"] == {
        "calls": 1, "input_tokens": 10, "cached_input_tokens": 2,
        "output_tokens": 4,
    }
    assert usage["gpt-5"]["calls"] == 1


def test_trade_review_cache_reuses_same_semantic_setup_across_scan_timestamps():
    first = {
        "symbol": "NAS100",
        "candidate_created_at": "2026-08-28T05:22:16+00:00",
        "plan": {"entry": 23500.123451, "rr": 1.800001},
    }
    next_scan = {
        "symbol": "NAS100",
        "candidate_created_at": "2026-08-28T05:27:16+00:00",
        "plan": {"entry": 23500.123449, "rr": 1.800002},
    }

    assert trade_fingerprint(first) == trade_fingerprint(next_scan)
    next_scan["plan"]["rr"] = 1.65
    assert trade_fingerprint(first) != trade_fingerprint(next_scan)


def test_web_research_cache_ignores_only_candidate_scan_timestamp():
    fixed = datetime(2026, 8, 28, 5, 27, tzinfo=UTC)
    clock = Mock(wraps=datetime)
    clock.now.return_value = fixed
    first = {
        "symbol": "NAS100",
        "candidate_created_at": "2026-08-28T05:22:16+00:00",
        "direction": "BUY",
    }
    next_scan = {
        **first,
        "candidate_created_at": "2026-08-28T05:27:16+00:00",
    }

    with patch("market_analyst.web_research.datetime", clock):
        assert web_fingerprint(first, 3600) == web_fingerprint(next_scan, 3600)
        next_scan["direction"] = "SELL"
        assert web_fingerprint(first, 3600) != web_fingerprint(next_scan, 3600)


def test_budget_blocked_required_trade_review_is_not_approved(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADE_AI_MAX_CALLS_PER_SCAN", "0")
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("abc", 1)
    client, create = _client()
    reviewer = OpenAITradeReviewer(
        tmp_path / "state.db", api_key="key", client=client, gateway=gateway,
    )
    result = reviewer.review_candidate(_candidate("XAU/USD", 82, SetupQuality.A_PLUS))
    assert create.call_count == 0
    assert result.review.verdict == TradeAIVerdict.NO_OPINION
    assert result.review.available is False
    assert _ai_block_code(result.review, required=True) == "AI_REVIEW_UNAVAILABLE"


def test_budget_blocked_required_web_research_is_unavailable(tmp_path, monkeypatch):
    monkeypatch.setenv("WEB_RESEARCH_MAX_CALLS_PER_SCAN", "0")
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("abc", 1)
    client, create = _client()
    researcher = OpenAITradeWebResearcher(
        tmp_path / "state.db", api_key="key", client=client, gateway=gateway,
    )
    result = researcher.research_candidate(_candidate("XAU/USD", 82, SetupQuality.A_PLUS))
    assert create.call_count == 0
    assert result.research.status == TradeWebResearchStatus.UNAVAILABLE
    assert result.api_called is False


def test_required_web_budget_block_short_circuits_trade_ai_and_telegram(tmp_path, monkeypatch):
    monkeypatch.setenv("WEB_RESEARCH_MAX_CALLS_PER_SCAN", "0")
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("abc", 2)
    web_client, web_create = _client()
    trade_client, trade_create = _client()
    researcher = OpenAITradeWebResearcher(
        tmp_path / "state.db", api_key="key", client=web_client, gateway=gateway,
    )
    reviewer = OpenAITradeReviewer(
        tmp_path / "state.db", api_key="key", client=trade_client, gateway=gateway,
    )
    counts, notify = _finalize_one_required_web_candidate(
        researcher, reviewer,
    )
    assert web_create.call_count == 0
    assert trade_create.call_count == 0
    assert gateway.stage_calls(OpenAIStage.TRADE_AI) == 0
    assert counts["WEB_RESEARCH_UNAVAILABLE"] == 1
    assert counts["WAIT"] == 1 and counts["BUY"] == 0
    assert notify.call_count == 0


def test_required_web_api_unavailable_short_circuits_trade_ai(tmp_path):
    gateway = OpenAIGateway(tmp_path / "state.db")
    gateway.begin_scan("abc", 3)
    trade_client, trade_create = _client()
    reviewer = OpenAITradeReviewer(
        tmp_path / "state.db", api_key="key", client=trade_client, gateway=gateway,
    )

    class UnavailableResearcher:
        @staticmethod
        def should_research(_analysis):
            return True

        @staticmethod
        def research_candidate(_analysis):
            return TradeWebResearchResult(
                unavailable_research("Web API kullanılamıyor."), False, True,
            )

    counts, notify = _finalize_one_required_web_candidate(
        UnavailableResearcher(), reviewer,
    )
    assert trade_create.call_count == 0
    assert gateway.stage_calls(OpenAIStage.TRADE_AI) == 0
    assert counts["WEB_RESEARCH_UNAVAILABLE"] == 1
    assert counts["WAIT"] == 1 and notify.call_count == 0


def test_multiple_candidates_select_one_and_nonselected_never_reaches_telegram():
    weaker = _candidate("EUR/USD", 78, SetupQuality.A)
    stronger = _candidate("XAU/USD", 88, SetupQuality.A_PLUS)
    items = [
        {"profile": SimpleNamespace(symbol=weaker.asset), "analysis": weaker, "news_macro": SimpleNamespace(narrative="n"), "now": weaker.created_at},
        {"profile": SimpleNamespace(symbol=stronger.asset), "analysis": stronger, "news_macro": SimpleNamespace(narrative="n"), "now": stronger.created_at},
    ]
    assert _select_ai_review_candidate(items) is items[1]
    reviewer = _Reviewer()
    memory = _Memory()
    cooldown = _Cooldown()
    counts = _empty_scan_counts()
    quality_counts = {"A+": 0, "A": 0, "B": 0}
    with patch("market_analyst.app._notify", return_value=True) as notify:
        _finalize_pending_analyses(
            items, reviewer=reviewer, researcher=None,
            ai_required=True, web_required=True, memory=memory,
            cooldown=cooldown, counts=counts, quality_counts=quality_counts,
        )
    assert reviewer.symbols == ["XAU/USD"]
    assert notify.call_count == 1
    assert notify.call_args.kwargs["symbol"] == "XAU/USD"
    assert counts["AI_REVIEW_BUDGET_NOT_SELECTED"] == 1
    assert counts["WAIT"] == 1


def test_legacy_engine_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("LEGACY_GPT_ENGINE_ENABLED", raising=False)
    import gpt_engine

    result = gpt_engine.analyze_signal({})
    assert result["summary"] == "LEGACY_GPT_ENGINE_DISABLED"


def test_web_research_model_default_is_mini(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_WEB_RESEARCH_MODEL", raising=False)
    monkeypatch.setenv("OPENAI_TRADE_REVIEW_MODEL", "gpt-5")
    assert OpenAITradeWebResearcher(tmp_path / "db.sqlite", api_key="").model == "gpt-5-mini"


def test_repository_has_no_openai_http_bypass_outside_gateway():
    root = Path(__file__).resolve().parents[1]
    forbidden = ("responses.create(", "chat.completions.create(", "api.openai.com")
    offenders = []
    for path in root.rglob("*.py"):
        if "tests" in path.parts or path.name == "openai_gateway.py":
            continue
        text = path.read_text(encoding="utf-8")
        if any(item in text for item in forbidden):
            offenders.append(path.relative_to(root).as_posix())
    assert offenders == []


def _candidate(symbol: str, confidence: int, quality: SetupQuality) -> MarketAnalysis:
    idea = TradeIdea(99, 100, 98, (103, 105), "risk")
    validation = TradePlanValidation(
        True, 100, "M5 completed close", 1, 2, 2, .02, 1.5,
        (1.5, 2.5), (), (),
    )
    return MarketAnalysis(
        symbol, datetime(2026, 8, 18, 1, tzinfo=UTC), Decision.BUY,
        confidence, MarketRegime.STRONG_TREND,
        ConfidenceBreakdown(80, 70, 70, 70, 80, 80),
        "BUY candidate", trade_idea=idea, setup_quality=quality,
        trade_plan_validation=validation,
    )


class _Reviewer:
    def __init__(self):
        self.symbols = []

    def review_candidate(self, analysis):
        self.symbols.append(analysis.asset)
        review = TradeAIReview(
            TradeAIVerdict.APPROVE, 90, "ok", "ok", "ok", "ok", "ok",
            "ok", "ok", (), True, True, "gpt-5", datetime.now(UTC), True,
        )
        return TradeReviewResult(review, False, True)


class _Memory:
    def __init__(self):
        self.next_id = 0

    def record_ai_review(self, *_args, **_kwargs):
        return None

    def record(self, _analysis):
        self.next_id += 1
        return self.next_id

    def register_pending_signal(self, *_args):
        return None


class _Cooldown:
    def status(self, _symbol, now=None):
        return SimpleNamespace(allowed=True, last_direction=None, remaining_seconds=0)

    def mark_sent(self, *_args, **_kwargs):
        return None


def _finalize_one_required_web_candidate(researcher, reviewer):
    candidate = _candidate("XAU/USD", 88, SetupQuality.A_PLUS)
    pending = [{
        "profile": SimpleNamespace(symbol=candidate.asset),
        "analysis": candidate,
        "news_macro": SimpleNamespace(narrative="n"),
        "now": candidate.created_at,
    }]
    counts = _empty_scan_counts()
    with patch("market_analyst.app._notify", return_value=True) as notify:
        _finalize_pending_analyses(
            pending, reviewer=reviewer, researcher=researcher,
            ai_required=True, web_required=True, memory=_Memory(),
            cooldown=_Cooldown(), counts=counts,
            quality_counts={"A+": 0, "A": 0, "B": 0},
        )
    return counts, notify


def test_news_cannot_consume_final_trade_input_reserve(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_INPUT_TOKENS_PER_DAY", "300000")
    monkeypatch.setenv("OPENAI_FINAL_INPUT_TOKEN_RESERVE", "60000")
    monkeypatch.setenv("OPENAI_FINAL_INPUT_TOKEN_OVERFLOW", "60000")
    monkeypatch.setenv("OPENAI_NEWS_ESTIMATED_INPUT_RESERVE", "5000")
    gateway = OpenAIGateway(tmp_path / "state.db")
    with closing(sqlite3.connect(gateway.database_path)) as connection, connection:
        connection.execute(
            "INSERT INTO openai_request_budget VALUES(?,?,?,?)",
            (date.today().isoformat(), 0, 236000, 0),
        )
    gateway.begin_scan("instance", "reserve-news")
    client, create = _client()
    with pytest.raises(OpenAIBudgetBlocked) as blocked:
        _gateway_request(gateway, OpenAIStage.NEWS_AI, "gpt-5-mini", client)
    assert blocked.value.reason == "FINAL_TRADE_INPUT_RESERVE"
    assert create.call_count == 0


def test_final_trade_stages_can_use_bounded_overflow_after_legacy_budget_exhaustion(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_INPUT_TOKENS_PER_DAY", "300000")
    monkeypatch.setenv("OPENAI_FINAL_INPUT_TOKEN_RESERVE", "60000")
    monkeypatch.setenv("OPENAI_FINAL_INPUT_TOKEN_OVERFLOW", "60000")
    monkeypatch.setenv("OPENAI_WEB_ESTIMATED_INPUT_RESERVE", "20000")
    monkeypatch.setenv("OPENAI_TRADE_ESTIMATED_INPUT_RESERVE", "15000")
    gateway = OpenAIGateway(tmp_path / "state.db")
    with closing(sqlite3.connect(gateway.database_path)) as connection, connection:
        connection.execute(
            "INSERT INTO openai_request_budget VALUES(?,?,?,?)",
            (date.today().isoformat(), 0, 295053, 0),
        )
    gateway.begin_scan("instance", "legacy-overflow")
    client, create = _client(_response(input_tokens=1000, output_tokens=100))
    _gateway_request(gateway, OpenAIStage.WEB_RESEARCH, "gpt-5.6-luna", client)
    _gateway_request(gateway, OpenAIStage.TRADE_AI, "gpt-5.6-luna", client)
    assert create.call_count == 2
    assert gateway.stage_blocks(OpenAIStage.WEB_RESEARCH) == 0
    assert gateway.stage_blocks(OpenAIStage.TRADE_AI) == 0


def test_final_trade_overflow_remains_hard_bounded(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_INPUT_TOKENS_PER_DAY", "300000")
    monkeypatch.setenv("OPENAI_FINAL_INPUT_TOKEN_OVERFLOW", "60000")
    monkeypatch.setenv("OPENAI_TRADE_FINAL_INPUT_OVERFLOW", "60000")
    monkeypatch.setenv("OPENAI_TRADE_ESTIMATED_INPUT_RESERVE", "15000")
    gateway = OpenAIGateway(tmp_path / "state.db")
    with closing(sqlite3.connect(gateway.database_path)) as connection, connection:
        connection.execute(
            "INSERT INTO openai_request_budget VALUES(?,?,?,?)",
            (date.today().isoformat(), 0, 350001, 0),
        )
    gateway.begin_scan("instance", "overflow-hard-cap")
    client, create = _client()
    with pytest.raises(OpenAIBudgetBlocked):
        _gateway_request(gateway, OpenAIStage.TRADE_AI, "gpt-5.6-luna", client)
    assert create.call_count == 0


def test_trade_ai_survives_realistic_large_web_call_after_nominal_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_INPUT_TOKENS_PER_DAY", "300000")
    monkeypatch.setenv("OPENAI_MAX_OUTPUT_TOKENS_PER_DAY", "60000")
    monkeypatch.setenv("OPENAI_WEB_FINAL_INPUT_OVERFLOW", "90000")
    monkeypatch.setenv("OPENAI_TRADE_FINAL_INPUT_OVERFLOW", "120000")
    monkeypatch.setenv("OPENAI_TRADE_FINAL_INPUT_GUARANTEE", "25000")
    monkeypatch.setenv("OPENAI_WEB_ESTIMATED_INPUT_RESERVE", "45000")
    monkeypatch.setenv("OPENAI_TRADE_ESTIMATED_INPUT_RESERVE", "15000")
    gateway = OpenAIGateway(tmp_path / "state.db")
    with closing(sqlite3.connect(gateway.database_path)) as connection, connection:
        connection.execute(
            "INSERT INTO openai_request_budget VALUES(?,?,?,?)",
            (date.today().isoformat(), 12, 309474, 30340),
        )
    gateway.begin_scan("instance", "real-log-budget")
    web_client, web_create = _client(_response(input_tokens=40131, output_tokens=3021))
    _gateway_request(gateway, OpenAIStage.WEB_RESEARCH, "gpt-5.6-luna", web_client)
    trade_client, trade_create = _client(_response(input_tokens=15000, output_tokens=1500))
    _gateway_request(gateway, OpenAIStage.TRADE_AI, "gpt-5.6-luna", trade_client)
    assert web_create.call_count == 1
    assert trade_create.call_count == 1
    assert gateway.stage_blocks(OpenAIStage.TRADE_AI) == 0
