from datetime import UTC, datetime, timedelta
import json

import pytest

from market_analyst.v51_stats import summarize

T = datetime(2026, 12, 21, tzinfo=UTC)
STEP = timedelta(minutes=5)


def trade(i, value=1., opened=None):
    return i, opened or T + 2*i*STEP, T + (2*i + 1)*STEP, value


def test_empty_and_invalid_are_safe_for_reporting():
    invalid = [None, (), trade(1, None), trade(2, float("nan")), trade(3, float("inf")),
               trade(4, True), trade(5, opened=T.replace(tzinfo=None)), trade(6, opened=T+20*STEP)]
    out = summarize(invalid)
    assert out["invalid_results"] == len(invalid)
    assert out["n"] == 0 and out["wilson_95_pct"] == [None, None]
    assert out["observed_goal_met"] is None and out["insufficient_sample"]
    json.dumps(out, allow_nan=False)


def test_duplicates_disagreements_and_breakevens():
    sample = [trade(0), trade(0), trade(1, -2), trade(2, -1), trade(3, .01), trade(4, 1),
              trade(4, -1)]
    out = summarize(reversed(sample))
    assert (out["n"], out["wins"], out["breakeven"]) == (4, 1, 1)
    assert out["duplicate_rows"] == 2 and out["conflicting_ids"] == 1
    assert out["win_rate_pct"] == 25 and out["decisive_win_rate_pct"] == pytest.approx(100/3)
    assert out["total_r"] == pytest.approx(-1.99) and out["mean_r"] == pytest.approx(-1.99/4)
    assert out["profit_factor"] == pytest.approx(1.01/3)
    assert out["max_drawdown_r"] == 3


def test_strict_boundary_at_each_window_and_no_early_holdout():
    sample = [trade(i) for i in range(19)]
    assert summarize(sample)["forward"]["n"] == 0
    sample += [trade(19), trade(20, -10, opened=trade(19)[2]), trade(21, -4, opened=T)]
    sample += [trade(i) for i in range(22, 42)]
    sample += [trade(42, -15, opened=trade(41)[2]), trade(43, -5, opened=T)]
    sample += [trade(i) for i in range(44, 143)]
    out = summarize(reversed(sample))
    assert out["first"]["n"] == out["forward"]["n"] == 20
    assert out["forward"]["mean_r"] == out["independent"]["mean_r"] == 1
    assert out["independent"]["n"] == 99
    assert out["insufficient_sample"] and out["observed_goal_met"] is None
    assert out["n"] == 143
    json.dumps(out, allow_nan=False)


@pytest.mark.parametrize("wins,met", [(70, False), (71, True), (100, True), (0, False)])
def test_goal_uses_frozen_independent_100_and_never_promotes(wins, met):
    sample = [trade(i, -1) for i in range(40)]
    sample += [trade(i, 1 if i < 40+wins else -4) for i in range(40, 140)]
    sample += [trade(i, 100) for i in range(140, 160)]
    out = summarize(reversed(sample))
    test = out["independent"]
    assert test["n"] == 100 and test["wins"] == wins
    assert out["observed_goal_met"] is met and not out["insufficient_sample"]
    assert not out["automatic_promotion"] and not out["profitability_verified"]
    lo, hi = test["wilson_95_pct"]
    assert 0 <= lo <= wins <= hi <= 100
    if wins == 71:
        assert lo < 70 and test["mean_r"] < 0
    json.dumps(out, allow_nan=False)
