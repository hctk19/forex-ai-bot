from backtest_engine import Outcome, ReplaySignal, simulate_signal, summarize_results, walk_forward_backtest
from research_engine import confidence_calibration, expectancy, grouped_expectancy, threshold_grid, infer_asset_class
from learning_engine import recommend_weights


def candles(*bars):
    return [{"open": o, "high": h, "low": l, "close": c} for o,h,l,c in bars]


def test_entry_then_tp_is_real_win_and_r_multiple():
    data = candles((100,101,99,100),(100,100.5,99.5,100),(100,102.2,99.8,102))
    s = ReplaySignal("EUR/USD","BUY",0,99.9,100.1,99.0,102.0,70,"A","TREND","FX",72)
    r = simulate_signal(s, data, entry_valid_bars=2, max_holding_bars=3)
    assert r.outcome == Outcome.TP
    assert r.triggered_index == 1
    assert r.r_multiple and r.r_multiple > 1.8


def test_same_bar_tp_sl_is_ambiguous_not_fake_win():
    data = candles((100,101,99,100),(100,103,98,101))
    s = ReplaySignal("WTI","BUY",0,99.9,100.1,99.0,102.0)
    r = simulate_signal(s, data)
    assert r.outcome == Outcome.AMBIGUOUS
    assert r.r_multiple is None


def test_not_triggered_is_distinct_from_loss():
    data = candles((100,101,99,100),(105,106,104,105),(106,107,105,106))
    s = ReplaySignal("GER40","BUY",0,99.9,100.1,99.0,102.0)
    r = simulate_signal(s, data, entry_valid_bars=2)
    assert r.outcome == Outcome.NOT_TRIGGERED


def test_walk_forward_evaluator_only_sees_past_slice():
    data = candles(*[(100+i,101+i,99+i,100+i) for i in range(8)])
    seen = []
    def evaluator(i, hist):
        seen.append((i, len(hist["5m"])))
        return []
    walk_forward_backtest({"5m": data}, evaluator, warmup_bars=3)
    assert seen[0] == (3, 4)
    assert all(length == i + 1 for i, length in seen)


def test_expectancy_calibration_and_asset_regime_breakdown():
    rows = [
        {"symbol":"WTI","outcome":"TP","r_multiple":"2","confidence":"70","regime":"TREND","score":"72"},
        {"symbol":"WTI","outcome":"SL","r_multiple":"-1","confidence":"72","regime":"TREND","score":"74"},
        {"symbol":"EUR/USD","outcome":"TP","r_multiple":"1.5","confidence":"65","regime":"RANGE","score":"68"},
    ]
    stats = expectancy(rows)
    assert round(stats["expectancy_r"], 3) == round((2-1+1.5)/3, 3)
    cal = confidence_calibration(rows, bin_size=5)
    assert cal
    grouped = grouped_expectancy(rows, ("asset_class","regime"))
    assert {g["asset_class"] for g in grouped} == {"ENERGY","FX"}
    assert infer_asset_class("NAS100") == "INDEX"
    assert threshold_grid(rows, score_thresholds=[60], confidence_thresholds=[60])[0]["trades"] == 3


def test_learning_is_recommendation_only_and_never_auto_apply():
    rows = []
    for i in range(40):
        rows.append({"result":"TP" if i < 30 else "SL", "rr":"2" if i < 30 else "1", "regime":"TREND", "features":"EMA,MACD"})
    proposal = recommend_weights(rows, min_samples=20)
    assert proposal["mode"] == "RECOMMENDATION_ONLY"
    assert proposal["auto_apply"] is False
    assert "proposed_weights" in proposal
