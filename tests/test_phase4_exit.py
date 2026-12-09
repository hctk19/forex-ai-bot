from datetime import UTC, datetime, timedelta
import sqlite3

import pytest

from market_analyst import exit_trials, phase4_exit
from market_analyst.agents.core import Candidate
from market_analyst.models import Candle


OPEN = datetime(2026, 12, 10, 10, 6, 13, tzinfo=UTC)
FIRST = OPEN.replace(minute=10, second=0)
STEP = timedelta(minutes=5)
SYMBOL = "EUR/USD"


@pytest.fixture
def db():
    with sqlite3.connect(":memory:") as connection:
        exit_trials.initialize(connection)
        yield connection


def register(db, trade_id=1, *, phase4=True, source="ig", atr=1):
    position = Candidate(symbol=SYMBOL, side="BUY", entry=100, stop=99,
                         target=104, bid=100, ask=100, atr=atr,
                         strategy_id="instrument_v1_EURUSD_test")
    review = {"findings": [{"agent": "risk_manager", "metrics": {"entry_reference": 100}}],
              "entry_audit": {"providers": {"5m": source}}}
    exit_trials.admit(db, trade_id, position, review, OPEN, phase4=phase4)


def bar(at, high, low, close, start=100):
    return Candle(timestamp=at, open=start, high=high, low=low, close=close)


def play(db, bars, source="ig"):
    exit_trials.observe(db, SYMBOL, bars, bars[-1].timestamp + STEP, 300, candle_source=source)


def test_all_variants_compare_against_same_forward_entry(db):
    register(db)
    register(db, 2, phase4=False)
    bars = [bar(FIRST, 101.3, 99.9, 101.1), bar(FIRST + STEP, 100.3, 98.8, 99)]
    play(db, bars)
    play(db, bars)  # Replaying the same provider snapshot must not double count.
    result = phase4_exit.report(db)
    assert result["registered"] == result["common_closed"] == 1
    expected = {"partial_1r": .5, "breakeven_1r": 0, "atr_trail": -.4, "stall_30m_tighten": -1}
    for arm, value in expected.items():
        item = result["arms"][arm]
        assert item["pairwise"]["baseline_total_r"] == -1
        assert item["pairwise"]["variant_total_r"] == pytest.approx(value)
        assert item["same_all_arms"]["n"] == 1
        assert item["baseline_loss_segments"]["AT_LEAST_1R"]["n"] == 1
        assert item["evidence"] == "INSUFFICIENT_SAMPLE"
    peak, measured = db.execute(
        "SELECT baseline_peak_net_r,baseline_measured_bars FROM phase4_exit_cohort"
    ).fetchone()
    assert peak == pytest.approx(1.3)
    assert measured == 1


@pytest.mark.parametrize(("offset", "source", "reason"), [
    (1, "ig", "PHASE4_PRICE_PATH_GAP"),
    (0, "fallback", "PHASE4_CANDLE_SOURCE_CHANGED"),
    (0, None, "PHASE4_CANDLE_SOURCE_UNVERIFIED"),
])
def test_unverified_paths_are_excluded_only_from_new_cohort(db, offset, source, reason):
    register(db)
    register(db, 2, phase4=False)
    play(db, [bar(FIRST + offset * STEP, 100.4, 98.8, 99.3)], source)
    assert db.execute("SELECT DISTINCT exit_reason FROM v3_exit_trials WHERE trade_id=1").fetchall()[0][0] == reason
    assert db.execute("SELECT status FROM v3_exit_trials WHERE trade_id=2 AND policy='baseline'").fetchone()[0] == "CLOSED"
    result = phase4_exit.report(db)
    assert result["common_closed"] == 0
    assert all(arm["ambiguous"] == 1 and arm["pairwise"]["mean_delta_r"] is None
               for arm in result["arms"].values())


def test_both_levels_in_one_bar_create_no_matched_outcome(db):
    register(db)
    play(db, [bar(FIRST, 105, 98.8, 100)])
    result = phase4_exit.report(db)
    assert result["common_closed"] == 0
    assert result["arms"]["partial_1r"]["ambiguous"] == 1
    assert result["arms"]["partial_1r"]["pairwise"]["n"] == 0
    assert result["excluded_ambiguity"]["baseline:SAME_BAR_STOP_AND_TARGET_OR_PROTECTION"] == 1
    assert db.execute("SELECT baseline_measured_bars FROM phase4_exit_cohort").fetchone()[0] == 0


def test_missing_atr_leaves_pairwise_results_without_false_all_arm_match(db):
    register(db, atr=0)
    play(db, [bar(FIRST, 100.55, 99.5, 100.2), bar(FIRST + STEP, 100.3, 98.8, 99)])
    result = phase4_exit.report(db)
    assert result["common_closed"] == 0
    assert result["arms"]["atr_trail"]["unavailable"] == 1
    assert result["arms"]["partial_1r"]["baseline_loss_segments"]["05_TO_1R"]["n"] == 1


def test_feature_defaults_off(monkeypatch):
    monkeypatch.delenv(phase4_exit.FLAG, raising=False)
    assert not phase4_exit.enabled()
    monkeypatch.setenv(phase4_exit.FLAG, "true")
    assert phase4_exit.enabled()
