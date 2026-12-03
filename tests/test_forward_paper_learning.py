import sqlite3
from types import SimpleNamespace
from datetime import UTC, datetime
from market_analyst.agents.core import Candidate
from market_analyst.paper_learning import micro_lot, apply_lessons, prior_closes


def candidate(symbol='NAS100'):
    return Candidate(symbol,'BUY',150,149,153,149.99,150)


def test_exposure_scenarios(monkeypatch):
    risk = {'entry_reference':150}
    assert micro_lot(candidate(),risk)['stop_usd'] == 1
    assert micro_lot(candidate('USD/JPY'),risk)['stop_usd'] == round(1000/149,2)
    assert micro_lot(candidate('EUR/JPY'),risk)['stop_usd'] is None
    monkeypatch.setenv('V3_PAPER_USD_TICK_SPECS','{"NAS100":{"tick_size":0.1,"usd_loss_per_tick_one_lot":1}}')
    assert micro_lot(candidate(),risk)['stop_usd'] == .1


def test_feedback_requires_a_confirmed_close_after_repeated_losses():
    last = SimpleNamespace(close=151)
    prior = SimpleNamespace(high=152)
    rows = [(i,-1,1.4,10) for i in range(5)]
    adjusted, wait = apply_lessons(candidate(),rows,last,prior)
    assert wait and adjusted.strategy_evidence['paper_learning_v1']['givebacks'] == 5
    assert not apply_lessons(candidate(),rows[:4],last,prior)[1]
    last.close=153
    assert not apply_lessons(candidate(),rows,last,prior)[1]


def test_history_is_point_in_time_and_excludes_ambiguous(tmp_path):
    path = tmp_path/'paper.db'
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE v3_paper_trades(id,symbol,side,status,net_r,mfe_r,excursion_bars,closed_at,review_json)')
        for i,(status,date) in enumerate([('CLOSED','2026-12-01'),('AMBIGUOUS','2026-12-01'),('CLOSED','2026-12-03')]):
            db.execute('INSERT INTO v3_paper_trades VALUES (?,?,?,?,?,?,?,?,?)',
                       (i,'NAS100','BUY',status,-1,0,5,date,'{"strategy_id":"legacy_v3"}'))
    assert [r[0] for r in prior_closes(path,candidate(),datetime(2026,12,2,tzinfo=UTC),'REFERENCE_ASSUMED')] == [0]


def test_wick_reclaim_is_directional_and_has_a_separate_strategy():
    from dataclasses import replace
    from test_instrument_v1 import NOW, plan_data
    from market_analyst.models import Timeframe
    from market_analyst.instrument_strategies import propose
    for direction in ('BUY','SELL'):
        data = plan_data(direction)
        series = dict(data.series)
        item = series[Timeframe.M5]
        bars = list(item.candles)
        values = dict(open=100.60, high=100.82, low=100.13, close=100.79)
        if direction == 'SELL':
            values = dict(open=99.40, high=99.87, low=99.18, close=99.21)
        bars[-1] = replace(bars[-1], **values)
        series[Timeframe.M5] = replace(item,candles=bars)
        plan = propose(replace(data,series=series),now=NOW)
        assert plan['accepted'] and plan['strategy_id'].endswith('_wick')
        assert plan['side'] == direction
        assert plan['evidence']['checks']['ema_wick_rejection_close']


def test_repeated_measured_givebacks_stage_a_distant_first_target():
    from dataclasses import replace
    c = replace(candidate(), target=164)
    rows = [(i,-1,1.4,10) for i in range(5)]
    updated, wait = apply_lessons(c,rows,SimpleNamespace(close=153),SimpleNamespace(high=152))
    assert not wait and c.stop == updated.stop
    assert c.entry < updated.target < c.target and updated.target2 == c.target
    assert updated.strategy_evidence['paper_learning_v1']['action'] == 'STAGE_FIRST_EXIT'
