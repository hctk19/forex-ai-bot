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


def test_stalled_entries_need_a_close_near_the_directional_extreme():
    from dataclasses import replace
    rows = [(i, -1, .2, 5) for i in range(5)]
    for side in ('BUY', 'SELL'):
        c = replace(candidate(), side=side)
        prior = SimpleNamespace(high=150.5, low=149.5)
        bar = SimpleNamespace(high=152, low=148, close=151 if side == 'BUY' else 149)
        bar.close += -.1 if side == 'BUY' else .1
        adjusted, wait = apply_lessons(c, rows, bar, prior)
        assert wait and adjusted.strategy_evidence['paper_learning_v1']['stalled_losses'] == 5
        bar.close = bar.high if side == 'BUY' else bar.low
        assert not apply_lessons(c, rows, bar, prior)[1]


def test_dollar_target_scenarios_use_the_exit_exchange_rate():
    from dataclasses import replace
    c = replace(candidate('USD/JPY'), target2=156)
    exposure = micro_lot(c, {'entry_reference':150})
    assert exposure['gross_tp1_usd'] == round(3000 / 153, 2)
    assert exposure['gross_tp2_usd'] == round(6000 / 156, 2)
    assert micro_lot(candidate('EUR/JPY'), {'entry_reference':150})['gross_tp1_usd'] is None


def test_inside_bar_entry_requires_a_closed_break_of_the_mother_bar():
    from dataclasses import replace
    from test_instrument_v1 import NOW, plan_data
    from market_analyst.models import Timeframe
    from market_analyst.instrument_strategies import propose
    for side in ('BUY', 'SELL'):
        data = plan_data(side)
        item = data.series[Timeframe.M5]
        bars = list(item.candles)
        values = ((100.2,100.55,100.05,100.4), (100.3,100.48,100.2,100.39))
        for i, (o,h,l,c) in zip((-3,-2), values):
            if side == 'SELL':
                o,h,l,c = 200-o,200-l,200-h,200-c
            bars[i] = replace(bars[i],open=o,high=h,low=l,close=c)
        def result():
            return propose(replace(data,series={**data.series,Timeframe.M5:replace(item,candles=list(bars))}),now=NOW)
        assert result()['strategy_id'].endswith('_inside_break')
        bars[-1] = replace(bars[-1],close=100.53 if side=='BUY' else 99.47)
        assert not result()['strategy_id'].endswith('_inside_break')


def test_same_distance_ratio_different_dollar_payoff(monkeypatch):
    from dataclasses import replace
    monkeypatch.delenv('V3_PAPER_USD_TICK_SPECS', raising=False)
    jpy = micro_lot(replace(candidate('USD/JPY'), stop=149, target=152), {'entry_reference':150})
    nas = micro_lot(replace(candidate(), stop=19940, target=20120), {'entry_reference':20000})
    assert (jpy['stop_usd'], jpy['gross_planned_profit_usd'], jpy['gross_planned_rr']) == (6.71,13.16,1.96)
    assert (nas['stop_usd'], nas['gross_planned_profit_usd'], nas['gross_planned_rr']) == (60,120,2)


def test_split_targets_and_distinct_profit_tick_value(monkeypatch):
    from dataclasses import replace
    monkeypatch.setenv('V3_PAPER_USD_TICK_SPECS','{"NAS100":{"tick_size":1,"usd_loss_per_tick_one_lot":100,"usd_profit_per_tick_one_lot":200}}')
    result = micro_lot(replace(candidate(), target=152, target2=154), {'entry_reference':150})
    assert (result['scaled_tp1_usd'], result['scaled_tp2_usd']) == (2,4)
    assert (result['stop_usd'],result['gross_planned_profit_usd'],result['gross_planned_rr']) == (1,6,6)
