from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from market_analyst.app import _register_chase_pullback_watch
from market_analyst.decision import ExecutionQuality
from market_analyst.memory import AnalysisMemory

NOW = datetime(2026, 9, 10, 16, 30, tzinfo=UTC)


class _CaptureMemory:
    def __init__(self):
        self.values = None

    def upsert_chase_pullback_watch(self, **values):
        self.values = values


def _analysis(symbol="WTI", confidence=70, *, contradiction=False, path="STRICT", confirmation="STRONG_CONFIRMATION"):
    return SimpleNamespace(
        asset=symbol,
        confidence=confidence,
        review_context={
            "trend_path": path,
            "confirmation_tier": confirmation,
            "price_action_contradiction": contradiction,
            "trend_opposing_weight": 0,
            "technical": {"setup_atr": 2.0, "atr": 2.0},
            "latest_closed_candles": {"5m": {"close": 100.0}},
        },
    )


def test_strict_strong_wti_chase_registers_pullback_watch(monkeypatch):
    monkeypatch.setenv("CHASE_PULLBACK_TRIGGER_ATR", "0.35")
    memory = _CaptureMemory()
    ok = _register_chase_pullback_watch(
        memory, _analysis(), "BUY", {"blocked_at": "CHASE_GATE"},
        ExecutionQuality(70, True, True, market_open=True), NOW,
    )
    assert ok is True
    assert memory.values["reference_price"] == 100.0
    assert memory.values["trigger_price"] == 99.3


def test_chase_watch_does_not_relax_non_chase_or_weak_setups():
    execution = ExecutionQuality(70, True, True, market_open=True)
    assert _register_chase_pullback_watch(
        _CaptureMemory(), _analysis(path="PULLBACK_CONTINUATION"), "BUY",
        {"blocked_at": "CHASE_GATE"}, execution, NOW,
    ) is False
    assert _register_chase_pullback_watch(
        _CaptureMemory(), _analysis(confirmation="NORMAL_CONFIRMATION"), "BUY",
        {"blocked_at": "CHASE_GATE"}, execution, NOW,
    ) is False
    assert _register_chase_pullback_watch(
        _CaptureMemory(), _analysis(contradiction=True), "BUY",
        {"blocked_at": "CHASE_GATE"}, execution, NOW,
    ) is False
    assert _register_chase_pullback_watch(
        _CaptureMemory(), _analysis(), "BUY",
        {"blocked_at": "MIN_RR"}, execution, NOW,
    ) is False


def test_memory_watch_triggers_once_on_buy_pullback(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    memory.upsert_chase_pullback_watch(
        symbol="WTI", direction="BUY", confidence=70,
        reference_price=100.0, trigger_price=99.3, setup_atr=2.0,
        now=NOW, ttl_minutes=180,
    )
    first = memory.observe_chase_pullback_watches(
        "WTI", candle_at=NOW + timedelta(minutes=5), high=100.2, low=99.5,
        close=99.8, now=NOW + timedelta(minutes=5),
    )
    assert first == ()
    ready = memory.observe_chase_pullback_watches(
        "WTI", candle_at=NOW + timedelta(minutes=10), high=99.9, low=99.2,
        close=99.45, now=NOW + timedelta(minutes=10),
    )
    assert len(ready) == 1
    assert ready[0]["direction"] == "BUY"
    again = memory.observe_chase_pullback_watches(
        "WTI", candle_at=NOW + timedelta(minutes=15), high=99.8, low=99.0,
        close=99.3, now=NOW + timedelta(minutes=15),
    )
    assert again == ()


def test_memory_sell_watch_uses_high_for_retrace(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    memory.upsert_chase_pullback_watch(
        symbol="GER40", direction="SELL", confidence=72,
        reference_price=100.0, trigger_price=100.7, setup_atr=2.0,
        now=NOW, ttl_minutes=180,
    )
    ready = memory.observe_chase_pullback_watches(
        "GER40", candle_at=NOW + timedelta(minutes=5), high=100.8, low=99.8,
        close=100.4, now=NOW + timedelta(minutes=5),
    )
    assert len(ready) == 1
    assert ready[0]["direction"] == "SELL"
