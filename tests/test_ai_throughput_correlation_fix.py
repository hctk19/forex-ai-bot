"""Regressions for cooldown-aware AI throughput and correlation calibration."""

from __future__ import annotations

import hashlib
import logging
import random
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from market_analyst.app import (
    _cooldown_wait, _empty_scan_counts, _finalize_pending_analyses,
)
from market_analyst.contextual_evidence import CorrelationAssessment
from market_analyst.decision import (
    _candidate_relative_correlation_score, _correlation_gate_assessment,
)
from market_analyst.memory import AnalysisMemory
from market_analyst.models import (
    ConfidenceBreakdown, Decision, MarketAnalysis, MarketRegime, PriceZone,
    SetupQuality, Timeframe, TradeAIVerdict, TradeAIReview, TradeIdea,
    TradePlanValidation,
)
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.technical_evidence import EvidenceDirection
from market_analyst.trade_ai import TradeReviewResult
from market_analyst.trade_plan import build_trade_plan


def _candidate(symbol: str, confidence: int, quality=SetupQuality.A_PLUS):
    idea = TradeIdea(99, 100, 98, (103, 105), "risk")
    validation = TradePlanValidation(
        True, 100, "M5 completed close", 1, 2, 2, .02, 1.5,
        (1.5, 2.5), (), (),
    )
    analysis = MarketAnalysis(
        symbol, datetime(2026, 8, 21, 10, tzinfo=UTC), Decision.BUY,
        confidence, MarketRegime.STRONG_TREND,
        ConfidenceBreakdown(80, 70, 70, 70, 80, 80),
        "BUY candidate", trade_idea=idea, setup_quality=quality,
        trade_plan_validation=validation,
    )
    return {
        "profile": SimpleNamespace(symbol=symbol), "analysis": analysis,
        "news_macro": SimpleNamespace(narrative="n"), "now": analysis.created_at,
    }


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


class _Researcher:
    def __init__(self):
        self.symbols = []

    def should_research(self, _analysis):
        return True

    def research_candidate(self, analysis):
        self.symbols.append(analysis.asset)
        raise AssertionError("Cooldown candidate must not reach web research")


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
    def __init__(self, states):
        self.states = {key: list(value) for key, value in states.items()}
        self.marks = []

    def status(self, symbol, now=None):
        values = self.states.get(symbol, [True])
        allowed = values.pop(0) if len(values) > 1 else values[0]
        self.states[symbol] = values
        return SimpleNamespace(
            allowed=allowed, last_direction="BUY" if not allowed else None,
            remaining_seconds=1800 if not allowed else 0,
        )

    def mark_sent(self, symbol, direction, now=None):
        self.marks.append((symbol, direction))


def _finalize(items, cooldown, reviewer=None, researcher=None):
    reviewer = reviewer or _Reviewer()
    counts = _empty_scan_counts()
    with patch("market_analyst.app._notify", return_value=True) as notify:
        pipeline = _finalize_pending_analyses(
            items, reviewer=reviewer, researcher=researcher,
            ai_required=True, web_required=False, memory=_Memory(),
            cooldown=cooldown, counts=counts,
            quality_counts={"A+": 0, "A": 0, "B": 0},
        )
    return pipeline, counts, reviewer, notify


def test_top_ranked_cooldown_candidate_cleanly_becomes_wait(caplog):
    item = _candidate("XAU/USD", 95)
    researcher, reviewer = _Researcher(), _Reviewer()
    caplog.set_level(logging.INFO, logger="market_analyst")
    pipeline, counts, _, notify = _finalize(
        [item], _Cooldown({"XAU/USD": [False]}), reviewer, researcher,
    )
    converted = _cooldown_wait(item["analysis"])
    assert converted.decision == Decision.WAIT
    assert converted.reasons_against[-1].category == "cooldown"
    assert converted.reasons_against[-1].source == "PersistentCooldown"
    assert researcher.symbols == [] and reviewer.symbols == []
    assert notify.call_count == 0 and counts["COOLDOWN"] == 1
    assert counts["WAIT"] == 1 and counts["ERROR"] == 0
    assert '"decision": "WAIT"' in caplog.text
    assert "scan_finalize_error" not in caplog.text
    assert pipeline["deterministic_actionable"] == 1
    assert pipeline["cooldown_pre_ai_skips"] == 1


def test_next_eligible_candidate_is_selected_in_same_scan(caplog):
    caplog.set_level(logging.INFO, logger="market_analyst")
    top = _candidate("XAU/USD", 95)
    next_item = _candidate("EUR/USD", 88)
    pipeline, counts, reviewer, notify = _finalize(
        [top, next_item],
        _Cooldown({"XAU/USD": [False], "EUR/USD": [True, True]}),
    )
    assert reviewer.symbols == ["EUR/USD"]
    assert notify.call_args.kwargs["symbol"] == "EUR/USD"
    assert pipeline["ai_selected"] == 1 and pipeline["cooldown_pre_ai_skips"] == 1
    assert counts["COOLDOWN"] == 1 and counts["WAIT"] == 1
    assert counts["ERROR"] == 0 and "scan_finalize_error" not in caplog.text


def test_final_pre_telegram_cooldown_race_recheck_remains_active():
    item = _candidate("EUR/USD", 88)
    pipeline, counts, reviewer, notify = _finalize(
        [item], _Cooldown({"EUR/USD": [True, False]}),
    )
    assert reviewer.symbols == ["EUR/USD"]
    assert notify.call_count == 0 and counts["COOLDOWN"] == 1
    assert counts["ERROR"] == 0
    assert pipeline["trade_ai_approved"] == 1 and pipeline["telegram_sent"] == 0


def test_repeated_cooldown_candidate_never_consumes_review_quota():
    reviewer = _Reviewer()
    for _ in range(3):
        _finalize(
            [_candidate("EUR/USD", 88)], _Cooldown({"EUR/USD": [False]}),
            reviewer=reviewer,
        )
    assert reviewer.symbols == []


def test_expired_cooldown_allows_normal_review_and_delivery():
    cooldown = _Cooldown({"EUR/USD": [True, True]})
    pipeline, counts, reviewer, notify = _finalize(
        [_candidate("EUR/USD", 88)], cooldown,
    )
    assert reviewer.symbols == ["EUR/USD"] and notify.call_count == 1
    assert cooldown.marks == [("EUR/USD", "BUY")]
    assert pipeline["telegram_sent"] == 1
    assert counts["ERROR"] == 0


def test_one_opposite_dxy_score_70_is_soft_and_reduces_relative_confidence():
    correlation = CorrelationAssessment(
        EvidenceDirection.BULLISH, 70, ("DXY up",), (),
        bullish_sources=("DXY",), source_details=("DXY:positive",),
    )
    audit = _correlation_gate_assessment(correlation, EvidenceDirection.BEARISH)
    assert audit["result"] == "SOFT_CONFLICT"
    assert audit["independent_sources"] == 1
    assert _candidate_relative_correlation_score(
        correlation, TrendDirection.BEARISH,
    ) == 30


def test_two_independent_opposite_sources_score_80_hard_block():
    correlation = CorrelationAssessment(
        EvidenceDirection.BULLISH, 80, ("DXY up", "US10Y up"), (),
        bullish_sources=("DXY", "US10Y"),
        source_details=("DXY:positive", "US10Y:positive"),
    )
    audit = _correlation_gate_assessment(correlation, EvidenceDirection.BEARISH)
    assert audit["result"] == "HARD_BLOCK"
    assert audit["independent_sources"] == 2


def test_delivery_telemetry_warns_on_repeated_budget_or_cooldown_starvation(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    now = datetime.now(UTC)
    for _ in range(2):
        memory.record_signal_pipeline(now, {
            "deterministic_actionable": 1, "ai_selected": 0,
            "trade_ai_approved": 0, "telegram_attempted": 0,
            "telegram_sent": 0, "telegram_failed": 0,
            "cooldown_pre_ai_skips": 1, "web_budget_blocks": 0,
            "trade_ai_budget_blocks": 0,
        }, {"A+": 1, "A": 0})
    status = memory.signal_delivery_status(now)
    assert status["deterministic_occurrences"] == 2
    assert status["cooldown_pre_ai_skips"] == 2
    assert status["status"] == "WARNING"


def test_delivery_telemetry_warns_on_approved_telegram_failures(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    now = datetime.now(UTC)
    for _ in range(2):
        memory.record_signal_pipeline(now, {
            "deterministic_actionable": 1, "ai_selected": 1,
            "trade_ai_approved": 1, "telegram_attempted": 1,
            "telegram_sent": 0, "telegram_failed": 1,
            "cooldown_pre_ai_skips": 0, "web_budget_blocks": 0,
            "trade_ai_budget_blocks": 0,
        }, {"A+": 1, "A": 0})
    status = memory.signal_delivery_status(now)
    assert status["deterministic_occurrences"] == 2
    assert status["ai_approved"] == 2
    assert status["telegram_failed"] == 2
    assert status["telegram_sent"] == 0
    assert status["status"] == "WARNING"


def test_delivery_telemetry_normal_for_no_candidates_or_clean_success(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    now = datetime.now(UTC)
    empty = memory.signal_delivery_status(now)
    assert empty["deterministic_occurrences"] == 0
    assert empty["status"] == "NORMAL"
    memory.record_signal_pipeline(now, {
        "deterministic_actionable": 1, "ai_selected": 1,
        "trade_ai_approved": 1, "telegram_attempted": 1,
        "telegram_sent": 1, "telegram_failed": 0,
        "cooldown_pre_ai_skips": 0, "web_budget_blocks": 0,
        "trade_ai_budget_blocks": 0,
    }, {"A+": 1, "A": 0})
    assert memory.signal_delivery_status(now)["status"] == "NORMAL"


def test_1200_randomized_default_trade_plan_outputs_match_authorized_baseline():
    # Reference-paper mode now honors group RR floors; default behavior stays covered below.
    source = Path(__file__).parents[1] / "market_analyst" / "trade_plan.py"
    assert hashlib.sha256(source.read_bytes()).hexdigest() == (
            # Includes the existing rejection of invalid scalp target selections.
            # The independent 1,200-case output digest below remains fixed.
            "9c330717bfb10c4b192cf9ab318d92167045ef07e5bd21decafc377001e96d74"
    )
    rng = random.Random(20260821)
    digest = hashlib.sha256()
    for index in range(1200):
        reference = rng.uniform(25, 2500)
        atr = reference * rng.uniform(.001, .02)
        direction = rng.choice((TrendDirection.BULLISH, TrendDirection.BEARISH))
        zones = []
        for zone_index in range(rng.randint(2, 8)):
            center = reference + rng.uniform(-8, 8) * atr
            width = rng.uniform(.05, .8) * atr
            zones.append(PriceZone(
                f"z{zone_index}", center - width, center + width,
                rng.choice((Timeframe.M5, Timeframe.M15, Timeframe.H1, Timeframe.H4)),
                rng.choice(("support", "resistance", "demand", "supply", "liquidity")),
                rng.randint(20, 100), "fixture",
            ))
        kwargs = dict(
            direction=direction, reference_price=reference,
            reference_price_source="baseline", entry_zones=tuple(zones),
            target_zones=tuple(zones), setup_atr=atr,
            minimum_rr=rng.choice((1.5, 1.8, 2.0)), audit_symbol=f"R{index}",
        )
        digest.update(repr(build_trade_plan(**kwargs)).encode("utf-8"))
    assert digest.hexdigest() == (
        # Actionable plans and minimum RR are unchanged; eligible invalid
        # low-RR results now carry deterministic watch metadata.
        "6613169be13e3e25090fc6b03485da1c0603c6bf0fbb7c855dd14663519925e9"
    )
