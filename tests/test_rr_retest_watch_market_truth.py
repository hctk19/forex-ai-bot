from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from market_analyst.app import (
    _execution_with_freshness, _register_rr_retest_watch,
)
from market_analyst.decision import ExecutionQuality
from market_analyst.memory import AnalysisMemory


NOW = datetime(2026, 8, 28, 10, 0, tzinfo=UTC)


class CaptureMemory:
    def __init__(self):
        self.values = None

    def upsert_rr_retest_watch(self, **values):
        self.values = values


def _near_rr_analysis(actual_rr=1.39):
    return SimpleNamespace(
        asset="NAS100",
        confidence=72,
        review_context={
            "trend_path": "STRICT",
            "confirmation_tier": "STRONG_CONFIRMATION",
            "trend_opposing_weight": 0,
        },
        trade_plan_validation=SimpleNamespace(
            reference_price=100.0,
            stop_distance=10.0,
            setup_atr=10.0,
            tp_rr_values=(actual_rr,),
            minimum_rr=1.6,
        ),
    )


def test_closed_market_truth_is_bound_to_execution_gate():
    execution = ExecutionQuality(70, None, True, market_open=None)
    combined = _execution_with_freshness(execution, {
        "data_fresh": True,
        "reference": {"market_open": False},
    })
    assert combined.market_open is False


def test_execution_market_truth_has_priority_over_candle_metadata():
    execution = ExecutionQuality(70, None, True, market_open=True)
    combined = _execution_with_freshness(execution, {
        "data_fresh": True,
        "reference": {"market_open": False},
    })
    assert combined.market_open is True


def test_strong_near_rr_plan_registers_better_entry_without_lowering_rr():
    memory = CaptureMemory()
    registered = _register_rr_retest_watch(
        memory, _near_rr_analysis(), "BUY", {"blocked_at": "MIN_RR"},
        ExecutionQuality(70, True, True, market_open=True), NOW,
    )
    assert registered is True
    assert memory.values["minimum_rr"] == 1.6
    assert memory.values["current_rr"] == 1.39
    assert memory.values["desired_entry"] == pytest.approx(99.1923076923)


def test_deep_rr_can_register_when_required_pullback_is_structurally_reasonable():
    execution = ExecutionQuality(70, True, True, market_open=True)
    memory = CaptureMemory()
    assert _register_rr_retest_watch(
        memory, _near_rr_analysis(.07), "BUY",
        {"blocked_at": "MIN_RR"}, execution, NOW,
    ) is True
    assert memory.values["desired_entry"] < 100.0
    assert memory.values["desired_entry"] > memory.values["stop_price"]


def test_excessive_entry_repair_and_closed_market_are_not_registered(monkeypatch):
    execution = ExecutionQuality(70, True, True, market_open=True)
    monkeypatch.setenv("RR_RETEST_WATCH_MAX_PULLBACK_ATR", "0.10")
    assert _register_rr_retest_watch(
        CaptureMemory(), _near_rr_analysis(.07), "BUY",
        {"blocked_at": "MIN_RR"}, execution, NOW,
    ) is False
    assert _register_rr_retest_watch(
        CaptureMemory(), _near_rr_analysis(), "BUY",
        {"blocked_at": "MIN_RR"},
        ExecutionQuality(70, True, True, market_open=False), NOW,
    ) is False


def test_rr_watch_becomes_ready_only_on_favorable_closed_candle(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    memory.upsert_rr_retest_watch(
        symbol="NAS100", direction="BUY", confidence=72,
        current_rr=1.39, minimum_rr=1.6, reference_price=100,
        stop_price=90, target_price=113.9, desired_entry=99.1923,
        now=NOW,
    )
    assert memory.observe_rr_retest_watches(
        "NAS100", candle_at=NOW + timedelta(minutes=5),
        high=101, low=99.4, close=99.5, now=NOW + timedelta(minutes=5),
    ) == ()
    ready = memory.observe_rr_retest_watches(
        "NAS100", candle_at=NOW + timedelta(minutes=10),
        high=99.6, low=99.0, close=99.1, now=NOW + timedelta(minutes=10),
    )
    assert len(ready) == 1
    assert ready[0]["direction"] == "BUY"
