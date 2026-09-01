"""Trade-plan realism and real final OpenAI review pipeline regressions."""

from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from market_analyst.analyst import _reference_price, analyze_market
from market_analyst.app import scan_once
from market_analyst.context import ContextAssessment
from market_analyst.decision import ExecutionQuality, decide
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.market_regime import RegimeAssessment
from market_analyst.market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias
from market_analyst.models import (
    AnalysisReason, Candle, ConfidenceBreakdown, Decision, MarketAnalysis, MarketRegime,
    PriceZone, SetupQuality, Timeframe, TradeAIReview, TradeAIVerdict, TradeIdea,
)
from market_analyst.multi_timeframe import AlignmentState, MultiTimeframeTrend, TrendDirection
from market_analyst.reporting import render_telegram_analysis
from market_analyst.technical_evidence import AdxState, TechnicalAssessment
from market_analyst.trade_ai import OpenAITradeReviewer, TradeReviewResult
from market_analyst.trade_plan import FAR_STOP_REASON, LOW_RR_REASON, build_trade_plan


def test_reference_price_hierarchy_live_then_m5_then_m15_then_h1():
    snapshot = _snapshot()
    live = ExecutionQuality(90, True, True, (), 101.25, "Canlı bid/ask orta fiyatı", 101.2, 101.3, 9.88)
    assert _reference_price(snapshot, live, Timeframe.H1) == (101.25, "Canlı bid/ask orta fiyatı")
    assert _reference_price(snapshot, ExecutionQuality(70, None, True), Timeframe.H1) == (100.5, "M5 kapanmış mum")
    without_m5 = MultiTimeframeData(
        "XAU/USD", {key: value for key, value in snapshot.series.items() if key != Timeframe.M5},
        snapshot.fetched_at,
    )
    assert _reference_price(without_m5, ExecutionQuality(70, None, True), Timeframe.H1) == (100.4, "M15 kapanmış mum")


def test_real_analyzer_passes_newer_m5_reference_into_trade_planning():
    captured = {}

    def capture_decide(**kwargs):
        captured.update(kwargs)
        return _non_actionable(Decision.WAIT)

    with patch("market_analyst.analyst.decide", side_effect=capture_decide):
        analyze_market(
            _snapshot(), created_at=datetime.now(UTC),
            execution=ExecutionQuality(70, None, True),
        )
    assert captured["price"] == 100.5
    assert captured["reference_price_source"] == "M5 kapanmış mum"
    assert captured["price"] != _snapshot().get(Timeframe.H1).latest.close


def test_far_h1_support_cannot_create_intraday_stop_when_m15_structure_exists():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH, reference_price=100,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(_zone("M15 destek", 98.8, 99.3, Timeframe.M15, "support"),),
        target_zones=(
            _zone("Uzak H1 destek", 80, 82, Timeframe.H1, "support"),
            _zone("M15 direnç", 102.5, 103, Timeframe.M15, "resistance"),
        ), setup_atr=1, minimum_rr=1.5,
    )
    assert validation.is_valid
    assert idea is not None and idea.invalidation == pytest.approx(98.6)
    assert validation.stop_atr_multiple == pytest.approx(1.4)


def test_only_far_structural_stop_converts_candidate_to_wait():
    structure = MarketStructureAnalysis(
        Timeframe.H1, StructureBias.BULLISH, (), (),
        (
            _zone("uzak destek", 90, 92, Timeframe.M15, "support"),
            _zone("direnç", 104, 105, Timeframe.H1, "resistance"),
        ), LiquiditySweep.NONE, ("yükseliş yapısı",),
    )
    result = decide(
        symbol="XAU/USD", created_at=datetime.now(UTC), price=100,
        trend=MultiTimeframeTrend(
            "XAU/USD", AlignmentState.ALIGNED_BULLISH, TrendDirection.BULLISH, 90, {}, ("uyum",),
        ), structure=structure,
        regime=RegimeAssessment(MarketRegime.STRONG_TREND, 80, ("trend",)),
        context=ContextAssessment(50, 50, (), (), (), ()),
        execution=ExecutionQuality(90, True, True), technical=_technical(1),
        entry_zones=structure.zones, planning_zones=structure.zones,
        setup_atr=1, reference_price_source="M5 kapanmış mum",
    )
    assert result.decision == Decision.WAIT
    assert result.trade_idea is None
    assert FAR_STOP_REASON in result.summary
    assert result.trade_plan_validation and not result.trade_plan_validation.is_valid


def test_rr_validates_nearest_real_target_and_never_manufactures_one():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH, reference_price=100,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(_zone("M15 destek", 98.8, 99.3, Timeframe.M15, "support"),),
        target_zones=(_zone("Yakın M15 direnç", 101.5, 101.8, Timeframe.M15, "resistance"),),
        setup_atr=1, minimum_rr=1.5,
    )
    assert idea is None
    assert not validation.is_valid
    assert validation.problems == (LOW_RR_REASON,)
    assert validation.tp_rr_values[0] < 1.5


def test_variable_targets_only_publish_defensible_zones():
    one, one_validation = _plan(TrendDirection.BULLISH, target_count=1)
    two, two_validation = _plan(TrendDirection.BULLISH, target_count=2)
    assert one_validation.is_valid and len(one.targets) == len(one.target_details) == 1
    assert two_validation.is_valid and len(two.targets) == len(two.target_details) == 2
    assert all("direnç" in item.source_zone for item in two.target_details)


@pytest.mark.parametrize(
    ("asset_class", "price", "atr"),
    [
        ("forex", 1.1000, .0010), ("index", 20_000, 100),
        ("metal", 2_500, 15), ("energy", 75, 1.2), ("crypto", 65_000, 800),
    ],
)
def test_normalized_atr_sanity_is_asset_class_independent(asset_class, price, atr):
    support = _zone(f"{asset_class} M15 destek", price - atr * 1.2, price - atr * .7, Timeframe.M15, "support")
    resistance = _zone(f"{asset_class} M15 direnç", price + atr * 2.2, price + atr * 2.6, Timeframe.M15, "resistance")
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH, reference_price=price,
        reference_price_source="M5 kapanmış mum", entry_zones=(support,),
        target_zones=(resistance,), setup_atr=atr, minimum_rr=1.5,
    )
    assert idea and validation.is_valid
    assert idea.invalidation < price < idea.targets[0]
    assert .5 <= validation.stop_atr_multiple <= 2.5
    assert all(math.isfinite(value) for value in (
        idea.entry_low, idea.entry_high, idea.invalidation, *idea.targets,
    ))


def test_sell_levels_are_directionally_valid_and_zone_based():
    idea, validation = _plan(TrendDirection.BEARISH, target_count=2)
    assert validation.is_valid
    assert idea.invalidation > idea.reference_price
    assert all(target < idea.reference_price for target in idea.targets)


def test_openai_trade_reviewer_uses_strict_responses_schema_and_persistent_cache():
    candidate = _candidate(Decision.BUY)
    client = _client("APPROVE", "Gerçek bölgelerle uyumlu işlem planı.")
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "AI_TRADE_REVIEW_ENABLED": "true", "AI_TRADE_REVIEW_CACHE_SEC": "900",
    }):
        path = Path(directory) / "reviews.db"
        reviewer = OpenAITradeReviewer(path, api_key="secret-key", client=client)
        first = reviewer.review_candidate(candidate)
        restarted = OpenAITradeReviewer(path, api_key="secret-key", client=client)
        second = restarted.review_candidate(candidate)
    assert first.review.verdict == TradeAIVerdict.APPROVE
    assert first.api_called and not first.cache_hit
    assert second.cache_hit and not second.api_called
    assert client.responses.create.call_count == 1
    kwargs = client.responses.create.call_args.kwargs
    assert kwargs["text"]["format"]["type"] == "json_schema"
    assert kwargs["text"]["format"]["strict"] is True
    assert "Respond in Turkish" in kwargs["input"]
    assert "Never invent news" in kwargs["input"]
    assert "secret-key" not in kwargs["input"]


@pytest.mark.parametrize("decision", [Decision.BUY, Decision.SELL])
def test_deterministic_candidate_plus_ai_approve_may_reach_telegram_and_memory(decision):
    candidate = _candidate(decision)
    client = _client("APPROVE", f"{decision.value} planındaki gerçek seviyeleri onaylıyorum.")
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "V2_STATE_DIR": directory, "AI_TRADE_REVIEW_ENABLED": "true",
        "AI_TRADE_REVIEW_REQUIRED": "true", "OPENAI_API_KEY": "secret-key",
    }), _single_asset_runtime(candidate), \
         patch("market_analyst.app._notify", return_value=True) as notify:
        reviewer = OpenAITradeReviewer(Path(directory) / "market_analyst.db", api_key="secret-key", client=client)
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(), trade_reviewer=reviewer,
        )
        message = notify.call_args.args[0]
        with closing(sqlite3.connect(Path(directory) / "market_analyst.db")) as connection:
            stored = connection.execute(
                "SELECT ai_verdict,ai_summary FROM analyses"
            ).fetchone()
            review_count = connection.execute("SELECT COUNT(*) FROM trade_ai_reviews").fetchone()[0]
    assert counts[decision.value] == 1
    assert "🤖 AI KISA YORUM" in message
    assert f"{decision.value} planındaki gerçek seviyeleri onaylıyorum." in message
    assert "Referans:" in message and "SL:" in message and "ATR" in message
    assert stored == ("APPROVE", f"{decision.value} planındaki gerçek seviyeleri onaylıyorum.")
    assert review_count == 1


@pytest.mark.parametrize(
    ("verdict", "required", "expected_code"),
    [
        ("REJECT", "true", "AI_REJECTED"),
        ("NO_OPINION", "true", "AI_NO_OPINION"),
    ],
)
def test_required_ai_non_approval_blocks_actionable_telegram(verdict, required, expected_code):
    candidate = _candidate(Decision.BUY)
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "V2_STATE_DIR": directory, "AI_TRADE_REVIEW_ENABLED": "true",
        "AI_TRADE_REVIEW_REQUIRED": required, "OPENAI_API_KEY": "secret-key",
    }), _single_asset_runtime(candidate), patch("market_analyst.app._notify") as notify:
        reviewer = OpenAITradeReviewer(
            Path(directory) / "market_analyst.db", api_key="secret-key",
            client=_client(verdict, "Son kontrol işlem adayını desteklemiyor."),
        )
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(), trade_reviewer=reviewer,
        )
        with closing(sqlite3.connect(Path(directory) / "market_analyst.db")) as connection:
            persisted = connection.execute(
                "SELECT ai_verdict,final_decision FROM trade_ai_reviews"
            ).fetchone()
    assert counts["WAIT"] == 1 and counts[expected_code] == 1
    notify.assert_not_called()
    assert persisted == (verdict, "WAIT")


def test_forced_quota_ai_reject_is_advisory_and_signal_stays_actionable():
    candidate = _candidate(Decision.BUY)
    candidate = replace(
        candidate,
        review_context={
            **candidate.review_context,
            "forced_daily_quota": True,
            "forced_quota_mode": "FAR_TARGET",
        },
    )
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "V2_STATE_DIR": directory,
        "V2_TELEGRAM_ENABLED": "true",
        "AI_TRADE_REVIEW_ENABLED": "true",
        "AI_TRADE_REVIEW_REQUIRED": "true",
        "FORCED_QUOTA_AI_VETO_ENABLED": "false",
        "OPENAI_API_KEY": "secret-key",
    }), _single_asset_runtime(candidate), \
         patch("market_analyst.app._notify", return_value=True) as notify:
        reviewer = OpenAITradeReviewer(
            Path(directory) / "market_analyst.db", api_key="secret-key",
            client=_client("REJECT", "Kota adayı normal sinyal standardını karşılamıyor."),
        )
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(),
            trade_reviewer=reviewer,
        )
        message = notify.call_args.args[0]
        with closing(sqlite3.connect(Path(directory) / "market_analyst.db")) as connection:
            persisted = connection.execute(
                "SELECT ai_verdict,final_decision FROM trade_ai_reviews"
            ).fetchone()

    assert counts["BUY"] == 1
    assert counts["AI_REJECTED"] == 0
    assert "ZORUNLU GÜNLÜK KOTA SİNYALİ" in message
    assert "KOTA İÇİN DANIŞMAN, VETO DEĞİL" in message
    assert "AKSİYON ALMA" not in message
    assert persisted == ("REJECT", "BUY")


def test_required_ai_unavailable_blocks_and_never_logs_api_key(caplog):
    candidate = _candidate(Decision.BUY)
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "V2_STATE_DIR": directory, "AI_TRADE_REVIEW_ENABLED": "true",
        "AI_TRADE_REVIEW_REQUIRED": "true", "OPENAI_API_KEY": "never-log-this-key",
    }), _single_asset_runtime(candidate), patch("market_analyst.app._notify") as notify, \
         caplog.at_level("INFO"):
        client = SimpleNamespace(responses=SimpleNamespace(create=Mock(side_effect=TimeoutError)))
        reviewer = OpenAITradeReviewer(
            Path(directory) / "market_analyst.db", api_key="never-log-this-key", client=client,
        )
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(), trade_reviewer=reviewer,
        )
    assert counts["WAIT"] == 1 and counts["AI_REVIEW_UNAVAILABLE"] == 1
    notify.assert_not_called()
    assert "never-log-this-key" not in caplog.text


def test_optional_unavailable_ai_keeps_deterministic_signal_and_marks_telegram():
    candidate = _candidate(Decision.BUY)
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "V2_STATE_DIR": directory, "AI_TRADE_REVIEW_ENABLED": "false",
        "AI_TRADE_REVIEW_REQUIRED": "false", "OPENAI_API_KEY": "",
    }), _single_asset_runtime(candidate), \
         patch("market_analyst.app._notify", return_value=True) as notify:
        reviewer = OpenAITradeReviewer(Path(directory) / "market_analyst.db")
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(), trade_reviewer=reviewer,
        )
        message = notify.call_args.args[0]
    assert counts["BUY"] == 1
    assert "AI İNCELEMESİ KULLANILAMADI / ZORUNLU DEĞİL" in message


@pytest.mark.parametrize("decision", [Decision.WAIT, Decision.NO_TRADE])
def test_wait_and_no_trade_never_call_final_trade_reviewer(decision):
    analysis = _non_actionable(decision)
    reviewer = SimpleNamespace(
        review_candidate=Mock(side_effect=AssertionError("must not be called")),
        metrics=lambda: {},
    )
    with TemporaryDirectory(dir=Path.cwd()) as directory, patch.dict(os.environ, {
        "V2_STATE_DIR": directory, "AI_TRADE_REVIEW_REQUIRED": "true",
    }), _single_asset_runtime(analysis):
        counts = scan_once(
            provider=_Provider(), articles=(), calendar=(), observations=(), trade_reviewer=reviewer,
        )
    assert counts[decision.value] == 1
    reviewer.review_candidate.assert_not_called()


def test_ai_review_cannot_change_direction_or_levels():
    candidate = _candidate(Decision.BUY)
    before = candidate.trade_idea
    client = _client("APPROVE", "Seviyeler değişmeden incelendi.")
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        result = OpenAITradeReviewer(
            Path(directory) / "db.sqlite", api_key="key", client=client,
        ).review_candidate(candidate)
    assert candidate.decision == Decision.BUY
    assert candidate.trade_idea == before
    assert not hasattr(result.review, "decision")
    assert not hasattr(result.review, "entry_low")


def _plan(direction: TrendDirection, *, target_count: int):
    if direction == TrendDirection.BULLISH:
        entry = (_zone("M15 destek", 98.8, 99.3, Timeframe.M15, "support"),)
        targets = tuple(
            _zone(f"direnç {index}", 102.5 + index * 2, 103 + index * 2, Timeframe.M15 if index == 0 else Timeframe.H1, "resistance")
            for index in range(target_count)
        )
    else:
        entry = (_zone("M15 direnç", 100.7, 101.2, Timeframe.M15, "resistance"),)
        targets = tuple(
            _zone(f"destek {index}", 96.8 - index * 2, 97.5 - index * 2, Timeframe.M15 if index == 0 else Timeframe.H1, "support")
            for index in range(target_count)
        )
    return build_trade_plan(
        direction=direction, reference_price=100, reference_price_source="M5 kapanmış mum",
        entry_zones=entry, target_zones=targets, setup_atr=1, minimum_rr=1.5,
    )


def _candidate(decision: Decision) -> MarketAnalysis:
    direction = TrendDirection.BULLISH if decision == Decision.BUY else TrendDirection.BEARISH
    idea, validation = _plan(direction, target_count=2)
    return MarketAnalysis(
        "NAS100", datetime(2026, 8, 14, 12, 0, tzinfo=UTC), decision, 81,
        MarketRegime.STRONG_TREND,
        ConfidenceBreakdown(85, 72, 68, 78, 88, 75, 82, 77, 70, 85),
        f"{decision.value}: deterministik kontroller geçti.",
        reasons_for=(
            AnalysisReason("trend", "H1, M15 ve M5 trend yönleri uyumlu.", 20, "multi_timeframe"),
            AnalysisReason("structure", "M15 bullish BOS ve korunan destek bölgesi mevcut.", 18, "market_structure"),
            AnalysisReason("technical", "RSI, MACD ve yükselen ADX yönü destekliyor.", 15, "technical_evidence"),
        ),
        reasons_against=(
            AnalysisReason("execution", "Broker spreadi işlem öncesinde doğrulanmalı.", -12, "execution"),
        ), trade_idea=idea,
        data_quality_notes=(
            "Broker spreadi manuel kontrol edilmeli.",
            "Haber kaynağı bulunmadı / güncel haber değerlendirmesi sınırlı.",
        ),
        setup_quality=SetupQuality.A_PLUS, trade_plan_validation=validation,
        review_context={
            "asset_class": "index",
            "timeframe_trends": {"1w": "bullish", "1d": "bullish", "4h": "bullish", "1h": "bullish", "15m": "bullish", "5m": "bullish"},
            "technical_evidence": {"RSI14": 61, "MACD": "bullish", "ADX": 31},
            "market_structure": {"bias": "bullish", "BOS": True},
            "news_macro_narrative": "USD baskısı sınırlı.",
        },
    )


def _non_actionable(decision: Decision) -> MarketAnalysis:
    return MarketAnalysis(
        "NAS100", datetime.now(UTC), decision, 50, MarketRegime.RANGE,
        ConfidenceBreakdown(50, 50, 50, 50, 50, 50),
        f"{decision.value}: koşullar uygun değil.", setup_quality=SetupQuality.B,
    )


def _client(verdict: str, summary: str):
    payload = {
        "verdict": verdict, "confidence": 84, "summary": summary,
        "decision_reason": "Deterministik yön ile sağlanan kanıtlar tutarlı.",
        "technical_assessment": "EMA, RSI, MACD ve ADX birlikte değerlendirildi.",
        "structure_assessment": "BOS ve M15 yapı yönü destekliyor.",
        "level_assessment": "Entry, yapısal SL ve gerçek bölge hedefleri makul.",
        "news_macro_assessment": "Sağlanan haber ve makro kanıtında sert çelişki yok.",
        "risk_assessment": "ATR normalize stop mesafesi kabul edilebilir.",
        "warnings": ["Broker spreadi işlem öncesinde doğrulanmalı."],
        "levels_plausible": verdict == "APPROVE",
        "risk_acceptable": verdict == "APPROVE",
    }
    create = Mock(return_value=SimpleNamespace(output_text=json.dumps(payload, ensure_ascii=False)))
    return SimpleNamespace(responses=SimpleNamespace(create=create))


def _single_asset_runtime(analysis):
    profile = SimpleNamespace(
        symbol="NAS100", preferred_timeframes=(Timeframe.M5,), asset_class="index",
    )
    return _PatchGroup(
        patch("market_analyst.app.list_asset_profiles", return_value=(profile,)),
        patch("market_analyst.app.build_provider_snapshot", return_value=_snapshot("NAS100")),
        patch("market_analyst.app.analyze_market", return_value=analysis),
        patch("market_analyst.app._apply_data_freshness_gate", side_effect=lambda item, *_args: item),
    )


class _PatchGroup:
    def __init__(self, *patchers):
        self.patchers = patchers

    def __enter__(self):
        for patcher in self.patchers:
            patcher.start()
        return self

    def __exit__(self, *_args):
        for patcher in reversed(self.patchers):
            patcher.stop()


class _Provider:
    def execution_quality(self, snapshot, allow_http=True):
        return ExecutionQuality(90, True, True, (), 100, "Canlı bid/ask orta fiyatı", 99.99, 100.01, 2)


def _snapshot(symbol: str = "XAU/USD") -> MultiTimeframeData:
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    prices = {Timeframe.H1: 100.3, Timeframe.M15: 100.4, Timeframe.M5: 100.5}
    series = {}
    for timeframe, close in prices.items():
        candle = Candle(now - timedelta(hours=1), close, close + .2, close - .2, close)
        series[timeframe] = CandleSeries(symbol, timeframe, (candle,), "test", now)
    return MultiTimeframeData(symbol, series, now)


def _zone(label, lower, upper, timeframe, kind):
    return PriceZone(label, lower, upper, timeframe, kind, 80, "Teyitli gerçek piyasa bölgesi.")


def _technical(atr: float) -> TechnicalAssessment:
    return TechnicalAssessment(
        (), 70, 10, 70, atr, 1, 32, 28, 4 / 3,
        AdxState.STRONG_RISING, ("teknik teyit",),
    )
