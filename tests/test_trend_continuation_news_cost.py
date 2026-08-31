"""Conservative continuation and batched NEWS_AI regressions."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from market_analyst.app import _log_openai_usage, _trend_path_diagnostic, scan_once
from market_analyst.context import ContextAssessment
from market_analyst.decision import (
    ExecutionQuality, TrendPath, assess_trend_path, decide,
)
from market_analyst.market_regime import RegimeAssessment
from market_analyst.market_structure import (
    LiquiditySweep, MarketStructureAnalysis, StructureBias,
)
from market_analyst.models import Decision, MarketRegime, Timeframe, TradePlanValidation
from market_analyst.multi_timeframe import (
    AlignmentState, MultiTimeframeTrend, TimeframeTrend, TrendDirection,
)
from market_analyst.news_macro import (
    EconomicEvent, NewsMacroContext, OpenAISemanticInterpreter, SourceArticle,
)
from market_analyst.openai_usage import OpenAIUsageStore
from market_analyst.semantic_news_cache import (
    PersistentSemanticNewsCache, SemanticNewsMetrics, article_id,
)
from market_analyst.trade_ai import OpenAITradeReviewer
from test_trade_plan_and_final_ai_review import _Provider, _non_actionable, _snapshot


BUY_CONTINUATION = {
    Timeframe.M5: TrendDirection.BEARISH,
    Timeframe.M15: TrendDirection.NEUTRAL,
    Timeframe.H1: TrendDirection.BULLISH,
    Timeframe.H4: TrendDirection.BULLISH,
    Timeframe.DAILY: TrendDirection.BULLISH,
    Timeframe.WEEKLY: TrendDirection.BULLISH,
}
SELL_CONTINUATION = {
    timeframe: (
        TrendDirection.BULLISH if value == TrendDirection.BEARISH
        else TrendDirection.BEARISH if value == TrendDirection.BULLISH
        else value
    )
    for timeframe, value in BUY_CONTINUATION.items()
}


@pytest.mark.parametrize(
    ("symbol", "direction", "directions"),
    (
        ("NAS100", TrendDirection.BULLISH, BUY_CONTINUATION),
        ("AUD/USD", TrendDirection.BULLISH, BUY_CONTINUATION),
        ("EUR/AUD", TrendDirection.BEARISH, SELL_CONTINUATION),
    ),
)
def test_production_pullback_fixtures_use_continuation(symbol, direction, directions):
    assessment = assess_trend_path(_trend(symbol, directions), direction)
    assert assessment.path == TrendPath.PULLBACK_CONTINUATION
    assert assessment.alignment_score == 94
    assert assessment.dominant_weight == 85
    assert assessment.opposing_weight == 5


def test_m15_opposition_blocks_continuation():
    directions = dict(BUY_CONTINUATION)
    directions[Timeframe.M15] = TrendDirection.BEARISH
    assert assess_trend_path(
        _trend("NAS100", directions), TrendDirection.BULLISH,
    ).path == TrendPath.BLOCK


def test_h4_opposition_blocks_continuation():
    directions = dict(BUY_CONTINUATION)
    directions[Timeframe.H4] = TrendDirection.BEARISH
    assert assess_trend_path(
        _trend("NAS100", directions), TrendDirection.BULLISH,
    ).path == TrendPath.BLOCK


def test_alignment_below_90_blocks_continuation():
    directions = dict(BUY_CONTINUATION)
    directions[Timeframe.DAILY] = TrendDirection.BEARISH
    assessment = assess_trend_path(_trend("NAS100", directions), TrendDirection.BULLISH)
    assert assessment.alignment_score == 67
    assert assessment.path == TrendPath.BLOCK


def test_opposing_weight_above_configured_maximum_blocks():
    directions = dict(BUY_CONTINUATION)
    directions[Timeframe.M15] = TrendDirection.BEARISH
    with patch.dict("os.environ", {
        "HTF_CONTINUATION_ALIGNMENT_MIN": "0",
        "HTF_CONTINUATION_MAX_OPPOSING_WEIGHT": "10",
    }):
        assessment = assess_trend_path(
            _trend("NAS100", directions), TrendDirection.BULLISH,
        )
    assert assessment.opposing_weight == 15
    assert assessment.path == TrendPath.BLOCK
    assert assessment.reason == "OPPOSING_WEIGHT_ABOVE_CONTINUATION_MAXIMUM"


@pytest.mark.parametrize(
    ("problem", "expected_fragment"),
    (
        ("Minimum risk/getiri oranı sağlanmıyor.", "risk/getiri"),
        ("Stop doğrulaması başarısız.", "Stop"),
    ),
)
def test_continuation_does_not_bypass_trade_plan_gates(problem, expected_fragment):
    validation = _invalid_validation(problem)
    with patch("market_analyst.decision.build_trade_plan", return_value=(None, validation)):
        result = _decide_with_trend(_trend("NAS100", BUY_CONTINUATION))
    assert result.decision == Decision.WAIT
    assert expected_fragment in result.waiting_conditions[0]
    assert result.trade_plan_validation == validation


def test_continuation_does_not_bypass_chase_gate():
    with patch("market_analyst.decision._is_chase", return_value=True):
        result = _decide_with_trend(_trend("NAS100", BUY_CONTINUATION))
    assert result.decision == Decision.WAIT
    assert "kovalanmamalı" in result.waiting_conditions[0]


def test_existing_strict_path_and_downstream_decision_are_preserved():
    directions = dict(BUY_CONTINUATION)
    directions[Timeframe.M15] = TrendDirection.BULLISH
    trend = _trend("NAS100", directions)
    assessment = assess_trend_path(trend, TrendDirection.BULLISH)
    validation = _invalid_validation("Minimum risk/getiri oranı sağlanmıyor.")
    with patch("market_analyst.decision.build_trade_plan", return_value=(None, validation)):
        result = _decide_with_trend(trend)
    assert assessment.path == TrendPath.STRICT
    assert result.decision == Decision.WAIT
    assert result.trade_plan_validation == validation


def test_intraday_match_cannot_be_strict_when_higher_timeframes_oppose():
    directions = {
        Timeframe.M5: TrendDirection.BULLISH,
        Timeframe.M15: TrendDirection.NEUTRAL,
        Timeframe.H1: TrendDirection.BULLISH,
        Timeframe.H4: TrendDirection.BEARISH,
        Timeframe.DAILY: TrendDirection.BEARISH,
        Timeframe.WEEKLY: TrendDirection.NEUTRAL,
    }

    assessment = assess_trend_path(
        _trend("EUR/CAD", directions), TrendDirection.BULLISH,
    )

    assert assessment.path == TrendPath.BLOCK
    assert assessment.dominant_weight < assessment.opposing_weight


def test_related_high_impact_event_outside_risk_window_is_not_a_hard_block():
    event = EconomicEvent(
        "US CPI", datetime(2026, 8, 18, 12, tzinfo=UTC), "high", ("USD",),
        "fixture", "https://example.com/calendar",
    )
    news_macro = NewsMacroContext(
        "NAS100", True, (), (), (event,), (), None,
        "Takvim olayı daha sonra.", (),
    )

    result = _decide_with_trend(
        _trend("NAS100", BUY_CONTINUATION), news_macro=news_macro,
    )

    assert result.decision != Decision.NO_TRADE
    assert not any("Yüksek etkili veri" in item for item in result.waiting_conditions)


def test_trend_path_telemetry_contains_exact_continuation_evidence():
    analysis = SimpleNamespace(
        asset="NAS100",
        review_context={
            "timeframe_trends": {
                timeframe.value: {"direction": direction.value}
                for timeframe, direction in BUY_CONTINUATION.items()
            },
        },
    )
    trace = _trend_path_diagnostic(analysis, "BUY")
    assert trace == {
        "symbol": "NAS100", "candidate": "BUY",
        "path": "PULLBACK_CONTINUATION", "alignment_score": 94,
        "dominant_weight": 85, "opposing_weight": 5,
        "M5": "BEARISH", "M15": "NEUTRAL", "H1": "BULLISH",
        "H4": "BULLISH", "D1": "BULLISH", "W1": "BULLISH",
        "reason": "HTF_DOMINANCE_WITH_M5_PULLBACK",
    }


def test_four_new_articles_use_one_news_ai_request_then_persistent_cache():
    now = datetime(2026, 8, 18, 10, tzinfo=UTC)
    articles = tuple(_article(index, now) for index in range(4))
    responses = _BatchResponses()
    interpreter = OpenAISemanticInterpreter(
        "key", model="gpt-5-mini", client=SimpleNamespace(responses=responses),
    )
    with TemporaryDirectory() as directory:
        database = Path(directory) / "state.db"
        first = PersistentSemanticNewsCache(
            database, interpreter, ("XAU/USD", "DXY"),
        ).interpret(articles)
        restarted = PersistentSemanticNewsCache(
            database, interpreter, ("XAU/USD", "DXY"),
        ).interpret(articles)

    assert first.metrics.openai_calls == 1
    assert first.metrics.articles_analyzed == 4
    assert len(first.assessments) == 4
    assert (first.metrics.input_tokens, first.metrics.cached_input_tokens, first.metrics.output_tokens) == (120, 20, 40)
    assert restarted.metrics.openai_calls == 0
    assert restarted.metrics.cache_hits == 4
    assert responses.call_count == 1
    assert responses.article_counts == [4]


def test_three_cached_plus_one_new_article_batches_only_the_new_article():
    now = datetime(2026, 8, 18, 10, tzinfo=UTC)
    original = tuple(_article(index, now) for index in range(4))
    extra = _article(4, now)
    responses = _BatchResponses()
    interpreter = OpenAISemanticInterpreter(
        "key", client=SimpleNamespace(responses=responses),
    )
    with TemporaryDirectory() as directory:
        cache = PersistentSemanticNewsCache(
            Path(directory) / "state.db", interpreter, ("XAU/USD", "DXY"),
        )
        cache.interpret(original)
        mixed = cache.interpret((*original[:3], extra))

    assert mixed.metrics.cache_hits == 3
    assert mixed.metrics.articles_analyzed == 1
    assert mixed.metrics.openai_calls == 1
    assert responses.article_counts == [4, 1]


def test_zero_new_articles_makes_zero_news_ai_calls():
    now = datetime(2026, 8, 18, 10, tzinfo=UTC)
    articles = tuple(_article(index, now) for index in range(2))
    responses = _BatchResponses()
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
    assert second.metrics.cache_hits == 2
    assert responses.call_count == 1


def test_article_identity_uses_canonical_url_and_normalized_content_hash():
    now = datetime(2026, 8, 18, 10, tzinfo=UTC)
    first = SourceArticle(
        "Fed decision", "Wire", "https://example.com/item?utm_source=rss",
        now, "Rates   were unchanged.",
    )
    same = SourceArticle(
        " Fed decision ", "WIRE", "https://example.com/item",
        now, " rates were unchanged. ",
    )
    changed = SourceArticle(
        "Fed decision", "Wire", "https://example.com/item",
        now, "Rates were increased.",
    )
    assert article_id(first) == article_id(same)
    assert article_id(first) != article_id(changed)


def test_irrelevant_long_article_is_filtered_before_news_ai():
    article = SourceArticle(
        "Local cooking festival publishes its complete weekend menu",
        "Lifestyle Wire", "https://example.com/menu", datetime.now(UTC),
        "Chefs discuss recipes, restaurants, desserts, and community activities.",
    )
    responses = _BatchResponses()
    interpreter = OpenAISemanticInterpreter(
        "key", client=SimpleNamespace(responses=responses),
    )
    with TemporaryDirectory() as directory:
        result = PersistentSemanticNewsCache(
            Path(directory) / "state.db", interpreter, ("XAU/USD", "EUR/USD"),
        ).interpret((article,))
    assert result.metrics.openai_calls == 0
    assert result.metrics.articles_analyzed == 0
    assert responses.call_count == 0


def test_news_model_is_independent_from_unchanged_trade_ai_model():
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "NEWS_AI_MODEL": "gpt-5-mini",
        "OPENAI_TRADE_REVIEW_MODEL": "gpt-5",
    }, clear=False):
        news = OpenAISemanticInterpreter("key", client=SimpleNamespace())
        trade = OpenAITradeReviewer(Path(directory) / "state.db", api_key="")
    assert news.model == "gpt-5-mini"
    assert trade.model == "gpt-5"


def test_48_b_quality_assets_make_no_trade_ai_or_web_research_calls():
    profiles = tuple(
        SimpleNamespace(
            symbol=f"TEST{index}", preferred_timeframes=(Timeframe.M5,),
            asset_class="index",
        )
        for index in range(48)
    )
    reviewer = Mock(metrics=lambda: {})
    researcher = Mock(metrics=lambda: {})
    analysis = _non_actionable(Decision.WAIT)
    with TemporaryDirectory() as directory, patch.dict("os.environ", {
        "V2_STATE_DIR": directory, "V2_TELEGRAM_ENABLED": "false",
    }), patch("market_analyst.app.list_asset_profiles", return_value=profiles), \
         patch("market_analyst.app.build_provider_snapshot", return_value=_snapshot()), \
         patch("market_analyst.app.analyze_market", return_value=analysis), \
         patch("market_analyst.app._apply_data_freshness_gate", side_effect=lambda item, *_args: item):
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(),
            trade_reviewer=reviewer, web_researcher=researcher,
        )
    assert counts["WAIT"] == 48
    reviewer.review_candidate.assert_not_called()
    researcher.research_candidate.assert_not_called()


def test_openai_usage_scan_and_daily_logs_use_real_response_values(caplog):
    now = datetime(2026, 8, 18, 10, tzinfo=UTC)
    news = SemanticNewsMetrics(4, 4, 0, 1, 4, 4, 120, 20, 40)
    trade = {"openai_calls": 1, "input_tokens": 300, "cached_input_tokens": 50, "output_tokens": 80}
    web = {"search_calls": 0}
    with TemporaryDirectory() as directory, caplog.at_level(logging.INFO):
        database = Path(directory) / "state.db"
        _log_openai_usage(database, now, news, trade, web)
        _log_openai_usage(database, now, news, trade, web)
        daily = OpenAIUsageStore(database).read(now.date())
    assert "OPENAI_USAGE | news_calls=1 | news_articles_analyzed=4" in caplog.text
    assert "input_tokens=420 | cached_input_tokens=70 | output_tokens=120" in caplog.text
    assert (daily.news_calls, daily.trade_ai_calls, daily.web_research_calls) == (2, 2, 0)
    assert (daily.input_tokens, daily.cached_input_tokens, daily.output_tokens) == (840, 140, 240)


def _trend(symbol: str, directions) -> MultiTimeframeTrend:
    weights = {
        Timeframe.WEEKLY: 25, Timeframe.DAILY: 25, Timeframe.H4: 20,
        Timeframe.H1: 15, Timeframe.M15: 10, Timeframe.M5: 5,
    }
    bullish = sum(weights[item] for item, value in directions.items() if value == TrendDirection.BULLISH)
    bearish = sum(weights[item] for item, value in directions.items() if value == TrendDirection.BEARISH)
    state = (
        AlignmentState.MIXED if bullish and bearish
        else AlignmentState.ALIGNED_BULLISH if bullish else AlignmentState.ALIGNED_BEARISH
    )
    dominant = TrendDirection.BULLISH if bullish >= bearish else TrendDirection.BEARISH
    score = round(max(bullish, bearish) / max(1, bullish + bearish) * 100)
    return MultiTimeframeTrend(
        symbol, state, dominant, score,
        {
            timeframe: TimeframeTrend(timeframe, direction, 70, 100, 101, 99, "fixture")
            for timeframe, direction in directions.items()
        },
        (),
    )


def _decide_with_trend(
    trend: MultiTimeframeTrend, *, news_macro: NewsMacroContext | None = None,
):
    return decide(
        symbol=trend.symbol, created_at=datetime(2026, 8, 18, 10, tzinfo=UTC),
        price=100, trend=trend, structure=_structure(StructureBias.BULLISH),
        regime=RegimeAssessment(MarketRegime.STRONG_TREND, 90, ()),
        context=ContextAssessment(50, 50, (), (), (), ()),
        execution=ExecutionQuality(90, True, True),
        news_macro=news_macro,
    )


def _structure(bias: StructureBias) -> MarketStructureAnalysis:
    return MarketStructureAnalysis(
        Timeframe.H1, bias, (), (), (), LiquiditySweep.NONE, ("fixture",),
    )


def _invalid_validation(problem: str) -> TradePlanValidation:
    return TradePlanValidation(
        False, 100, "fixture", 1, 0, 0, 0, 1.5,
        (), (problem,), (),
    )


def _article(index: int, now: datetime) -> SourceArticle:
    return SourceArticle(
        f"Federal Reserve interest rate decision update {index}", "Macro Wire",
        f"https://example.com/macro/{index}?utm_source=rss", now,
        "The central bank published a monetary policy and inflation update.",
    )


class _BatchResponses:
    def __init__(self) -> None:
        self.call_count = 0
        self.article_counts: list[int] = []

    def create(self, **kwargs):
        self.call_count += 1
        payload = json.loads(kwargs["input"].split("ARTICLES_JSON:\n", 1)[1])
        self.article_counts.append(len(payload))
        output = {"articles": [
            {
                "article_id": item["article_id"],
                "event_type": "central_bank",
                "summary": "Merkez bankası gelişmesi değerlendirildi.",
                "confidence": 80,
                "impacts": [{
                    "asset": "XAU/USD", "direction": "neutral", "strength": 20,
                    "rationale": "Yön etkisi ek veri gerektiriyor.",
                }],
            }
            for item in payload
        ]}
        return SimpleNamespace(
            output_text=json.dumps(output, ensure_ascii=False),
            usage=SimpleNamespace(
                input_tokens=120, output_tokens=40,
                input_tokens_details=SimpleNamespace(cached_tokens=20),
            ),
        )
