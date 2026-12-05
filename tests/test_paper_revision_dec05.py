from datetime import datetime
from types import SimpleNamespace

from market_analyst.quiet_hours import quiet_seconds
from market_analyst.paper_learning import validated_lessons
from market_analyst.agents.core import Candidate


def test_istanbul_quiet_boundaries():
    for stamp, seconds in [
        ('2026-12-04T23:59:59+03:00',0), ('2026-12-05T00:00:00+03:00',50*3600),
        ('2026-12-06T23:59:59+03:00',7201), ('2026-12-07T01:59:59+03:00',1),
        ('2026-12-07T02:00:00+03:00',0), ('2026-12-07T21:00:00+00:00',7200)]:
        assert quiet_seconds(datetime.fromisoformat(stamp)) == seconds


def test_sparse_history_only_proposes():
    c = Candidate('NAS100','BUY',150,149,153,149.99,150)
    rows = [(i,-1,.2,3) for i in range(40)]
    for n in (0,5,39,40):
        result, wait = validated_lessons(c,rows[:n],SimpleNamespace(close=151),SimpleNamespace(high=152))
        lesson = result.strategy_evidence['paper_learning_v1']
        assert wait == (n == 40)
        assert lesson['trade_ids'] == list(range(n))
        assert lesson['missing'] == 40-n

def test_quiet_restart_starts_listener_without_provider_start(monkeypatch):
    from market_analyst import app
    from unittest.mock import Mock
    provider, listener = Mock(),Mock()
    monkeypatch.setattr(app,'HybridMarketDataProvider',lambda:provider)
    monkeypatch.setattr('market_analyst.telegram_status.StatusCommandService',lambda path:listener)
    monkeypatch.setattr('market_analyst.storage_maintenance.maintain_storage',lambda *a,**kw:None)
    monkeypatch.setattr(app,'_configure_default_state_dir',lambda:None)
    monkeypatch.setattr(app,'_wait_for_session',lambda once:False)
    monkeypatch.setenv('RUN_ONCE','false')
    app._main_impl()
    listener.start.assert_called_once()
    provider.startup.assert_not_called()


def test_atr_stop_takes_effect_only_after_closed_bar(tmp_path):
    import sqlite3
    from datetime import timedelta
    from test_observed_costs_and_matched_exits import candidate,open_trade,NOW,Candle
    path=tmp_path/'paper.db'
    journal=open_trade(path,candidate(atr=.5))
    bar=Candle(NOW+timedelta(minutes=5),100,101.7,99.7,101.5)
    journal.observe('EUR/USD',[bar],NOW+timedelta(minutes=10))
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT status,stop FROM v3_exit_trials WHERE policy='atr_trail'").fetchone()==('OPEN',100.75)
        assert db.execute("SELECT stop FROM v3_paper_trades").fetchone()==(99,)

def test_closed_and_stale_quotes_stay_blocked_off_profile():
    from test_observed_costs_and_matched_exits import raw,NOW,snapshot
    from market_analyst.paper_costs import normalize_quote
    from datetime import timedelta
    for q in (raw(new_entry_allowed=False),raw(timestamp=NOW-timedelta(seconds=31))):
        assert not normalize_quote(q,snapshot(),NOW)['available']


def test_quiet_window_waits_once_until_resume(monkeypatch):
    from market_analyst import app
    from unittest.mock import Mock
    clock=iter((7200,0))
    monkeypatch.setattr(app,'quiet_seconds',lambda now:next(clock))
    sleeper=Mock()
    monkeypatch.setattr(app,'_sleep',sleeper)
    assert app._wait_for_session(False)
    sleeper.assert_called_once_with('ISTANBUL_QUIET_HOURS',7200)

def test_off_profile_uses_verified_market_instead_of_clock(tmp_path,monkeypatch):
    from market_analyst import instrument_strategies as planner
    from market_analyst import paper_costs
    from market_analyst.agents.family_gate import finalize_snapshot
    from market_analyst.agents.runtime import PaperJournal
    from test_instrument_v1 import NOW,plan_data,calendar,clear
    from test_observed_costs_and_matched_exits import raw
    data=plan_data()
    monkeypatch.setattr(planner,'session_evidence',lambda *args:dict(active=False,sessions=[]))
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    options=dict(now=NOW,calendar_batch=calendar(),news_sources_verified=True,instrument_mode=True,news_context=clear())
    for name,allowed in [('closed',False),('open',True)]:
        quote=paper_costs.normalize_quote(raw(now=NOW,new_entry_allowed=allowed,delay_status='REALTIME',delayed_price=False),data,NOW)
        monkeypatch.setattr(paper_costs,'capture_quote',lambda *a,**kw:quote)
        result=finalize_snapshot(data,provider=object(),journal=PaperJournal(tmp_path/name,team_lab=False),**options)
        assert result['paper_opened'] is allowed, result

def test_missing_quiet_path_cannot_turn_into_profit(tmp_path):
    import sqlite3
    from datetime import timedelta
    from test_observed_costs_and_matched_exits import candidate,open_trade,NOW,Candle
    path=tmp_path/'paper.db'
    journal=open_trade(path,candidate())
    stamp=NOW+timedelta(days=3)
    journal.observe('EUR/USD',[Candle(stamp,100,103,99.5,102)],stamp+timedelta(minutes=5),reconcile_quiet=True)
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT status,net_r FROM v3_paper_trades').fetchone()==('AMBIGUOUS',None)
        assert db.execute("SELECT count(*) FROM v3_exit_trials WHERE status='AMBIGUOUS'").fetchone()==(5,)

def test_proven_variant_reaches_strategy_reviewer(tmp_path):
    from dataclasses import replace
    from test_instrument_v1 import AgentIntegration, plan_data
    from market_analyst.models import Timeframe
    data=plan_data()
    item=data.series[Timeframe.M5]
    bars=list(item.candles)
    bars[-3]=replace(bars[-3],open=100.2,high=100.55,low=100.05,close=100.4)
    bars[-2]=replace(bars[-2],open=100.3,high=100.48,low=100.2,close=100.39)
    data=replace(data,series={**data.series,Timeframe.M5:replace(item,candles=bars)})
    _,review=AgentIntegration().open_plan(tmp_path/'variant.db',data=data)
    assert review['strategy_id'].endswith('_inside_break')
    assert review['paper_opened'], review['blockers']
