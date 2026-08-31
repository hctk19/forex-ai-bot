from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from market_analyst.app import _register_target_breakout_watch
from market_analyst.decision import ExecutionQuality
from market_analyst.memory import AnalysisMemory
from market_analyst.models import PriceZone, Timeframe
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.trade_plan import build_trade_plan


NOW = datetime(2026, 8, 28, 8, 0, tzinfo=UTC)


def _zone(label, lower, upper, timeframe, kind, strength=65):
    return PriceZone(label, lower, upper, timeframe, kind, strength, "fixture")


def _blocked_plan(*, confirmed=()):
    return build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("Pivot destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("Pivot direnç", 100.20, 100.40, Timeframe.M5, "resistance"),
            _zone("Pivot direnç", 100.55, 100.75, Timeframe.M15, "resistance"),
            _zone("Pivot direnç", 102.50, 102.80, Timeframe.H1, "resistance", 70),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        audit_symbol="EUR/SEK",
        confirmed_target_breakouts=confirmed,
    )


def test_low_rr_near_micro_zone_produces_breakout_watch_plan():
    idea, validation = _blocked_plan()

    assert idea is None
    assert validation.tp_rr_values[0] < validation.minimum_rr
    watch = validation.target_breakout_watch
    assert watch is not None
    assert watch.zone_timeframe == Timeframe.M5
    assert watch.zone_lower == pytest.approx(100.20)
    assert watch.zone_upper == pytest.approx(100.40)
    assert watch.farther_target_price == pytest.approx(102.50)
    assert watch.farther_target_rr >= validation.minimum_rr


def test_strong_66_confidence_candidate_can_register_watch_without_becoming_signal():
    _, validation = _blocked_plan()
    analysis = SimpleNamespace(
        asset="EUR/SEK", confidence=66, trade_plan_validation=validation,
        review_context={
            "decision_gate_audit": {
                gate: "PASS" for gate in (
                    "volatility", "execution", "trend", "structure",
                    "price_action", "correlation", "stop", "targets",
                )
            },
            "trend_path": "STRICT",
            "trend_opposing_weight": 0,
            "confirmation_tier": "STRONG_CONFIRMATION",
            "price_action_contradiction": False,
            "regime_gate_actual": "strong_trend",
        },
    )
    memory = _CaptureMemory()

    registered = _register_target_breakout_watch(
        memory, analysis, "BUY", {"blocked_at": "MIN_RR"},
        ExecutionQuality(70, True, True, market_open=True), NOW,
    )

    assert registered is True
    assert memory.values["confidence"] == 66


def test_confirmed_watch_retires_exactly_one_zone_then_recomputes_rr():
    confirmed = ({
        "direction": "BUY",
        "zone_lower": 100.20,
        "zone_upper": 100.40,
        "zone_timeframe": "5m",
        "zone_kind": "resistance",
    },)
    idea, validation = _blocked_plan(confirmed=confirmed)

    # The M15 barrier remains real. One confirmed watch cannot skip it too.
    assert idea is None
    assert validation.tp_rr_values[0] < validation.minimum_rr
    assert validation.target_breakout_watch is not None
    assert validation.target_breakout_watch.zone_timeframe == Timeframe.M15


def test_confirmed_watch_can_expose_next_valid_target_without_lowering_rr():
    confirmed = ({
        "direction": "BUY", "zone_lower": 100.20, "zone_upper": 100.40,
        "zone_timeframe": "5m", "zone_kind": "resistance",
    },)
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("Pivot destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("Pivot direnç", 100.20, 100.40, Timeframe.M5, "resistance"),
            _zone("Pivot direnç", 102.50, 102.80, Timeframe.H1, "resistance", 70),
        ),
        setup_atr=1.0, minimum_rr=1.5,
        confirmed_target_breakouts=confirmed,
    )

    assert idea is not None and validation.is_valid
    assert idea.targets[0] == pytest.approx(102.50)
    assert validation.tp_rr_values[0] >= 1.5
    assert any("iki kapanış ve ayrı retest" in note for note in validation.notes)


def test_h4_near_zone_is_never_registered_as_micro_breakout_watch():
    _, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("Pivot destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("Pivot direnç", 100.20, 100.40, Timeframe.H4, "resistance"),
            _zone("Pivot direnç", 102.50, 102.80, Timeframe.DAILY, "resistance"),
        ),
        setup_atr=1.0, minimum_rr=1.5,
    )
    assert validation.target_breakout_watch is None


class _CaptureMemory:
    def __init__(self):
        self.values = None

    def upsert_target_breakout_watch(self, **values):
        self.values = values


def test_registration_requires_strict_strong_noncontradictory_pipeline():
    _, validation = _blocked_plan()
    audit = {
        gate: "PASS" for gate in (
            "volatility", "execution", "trend", "structure", "price_action",
            "correlation", "stop", "targets",
        )
    }
    analysis = SimpleNamespace(
        asset="EUR/SEK", confidence=70, trade_plan_validation=validation,
        review_context={
            "decision_gate_audit": audit,
            "trend_path": "STRICT",
            "confirmation_tier": "STRONG_CONFIRMATION",
            "trend_opposing_weight": 0,
            "price_action_contradiction": False,
            "regime_gate_actual": "strong_trend",
        },
    )
    memory = _CaptureMemory()
    execution = ExecutionQuality(70, True, True, market_open=True)

    assert _register_target_breakout_watch(
        memory, analysis, "BUY", {"blocked_at": "MIN_RR"}, execution, NOW,
    ) is True
    assert memory.values["minimum_rr"] == 1.5
    assert memory.values["zone_timeframe"] == "5m"

    analysis.review_context["price_action_contradiction"] = True
    assert _register_target_breakout_watch(
        _CaptureMemory(), analysis, "BUY", {"blocked_at": "MIN_RR"},
        execution, NOW,
    ) is False


def _insert_watch(memory):
    memory.upsert_target_breakout_watch(
        symbol="EUR/SEK", direction="BUY", confidence=70,
        current_rr=.15, minimum_rr=1.5, reference_price=100.0,
        stop_price=98.6, farther_target_price=102.5,
        zone_lower=100.2, zone_upper=100.4, zone_timeframe="5m",
        zone_label="Pivot direnç", zone_kind="resistance",
        breakout_buffer=.1, now=NOW,
    )


def test_watch_requires_two_closes_then_a_separate_holding_retest(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    _insert_watch(memory)

    assert memory.observe_target_breakout_watches(
        "EUR/SEK", candle_at=NOW + timedelta(minutes=5),
        high=100.7, low=100.45, close=100.55, now=NOW + timedelta(minutes=5),
    ) == ()
    assert memory.observe_target_breakout_watches(
        "EUR/SEK", candle_at=NOW + timedelta(minutes=10),
        high=100.75, low=100.52, close=100.60, now=NOW + timedelta(minutes=10),
    ) == ()
    ready = memory.observe_target_breakout_watches(
        "EUR/SEK", candle_at=NOW + timedelta(minutes=15),
        high=100.62, low=100.45, close=100.52, now=NOW + timedelta(minutes=15),
    )

    assert len(ready) == 1
    assert ready[0]["direction"] == "BUY"


def test_failed_retest_invalidates_watch_and_never_bypasses(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    _insert_watch(memory)
    for minute, close in ((5, 100.55), (10, 100.60)):
        memory.observe_target_breakout_watches(
            "EUR/SEK", candle_at=NOW + timedelta(minutes=minute),
            high=close + .05, low=close - .05, close=close,
            now=NOW + timedelta(minutes=minute),
        )
    ready = memory.observe_target_breakout_watches(
        "EUR/SEK", candle_at=NOW + timedelta(minutes=15),
        high=100.55, low=100.05, close=100.10,
        now=NOW + timedelta(minutes=15),
    )

    assert ready == ()
