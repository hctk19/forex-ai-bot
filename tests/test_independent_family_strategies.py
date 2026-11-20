"""Independent family plans, replay safety, real routing and full-history accounting."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
import json
import sqlite3
import pytest
from market_analyst import app
from market_analyst.models import Candle, Timeframe, Decision, SetupQuality
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.family_strategies import propose, opening_range, VERSION
from market_analyst.agents.family_gate import finalize_snapshot
from market_analyst.agents.runtime import PaperJournal, CalendarBatch
from market_analyst.agents.lab import AgentLab
from market_analyst.paper_statistics import statistics, summarize
from market_analyst.telegram_status import status_text, authorized_command
from market_analyst.market_groups import coverage_payload
from market_analyst.assets import PROFILES

NOW = datetime(2026,11,20,15,30,tzinfo=UTC)
FAMILIES = [('EUR/USD','forex'),('XAU/USD','metals'),('BRENT','energy'),('NAS100','indices')]

def snapshot(symbol='EUR/USD', side='BUY', now=NOW):
    series={}
    for tf,seconds in ((Timeframe.M5,300),(Timeframe.M15,900),(Timeframe.H1,3600)):
        end=datetime.fromtimestamp(int(now.timestamp())//seconds*seconds,tz=UTC)
        bars=[]
        for i in range(80):
            close=100+i*.004
            bars.append(Candle(end-timedelta(seconds=seconds*(80-i)),close-.02,close+.3,close-.3,close))
        if tf != Timeframe.M5:
            bars[30]=replace(bars[30],high=105)
        else:
            if symbol=='EUR/USD':
                bars[-2]=replace(bars[-2],open=100.1,high=100.5,low=100,close=100.3)
                bars[-1]=replace(bars[-1],open=100.3,high=100.85,low=100.15,close=100.8)
            elif symbol in {'XAU/USD','XAG/USD'}:
                bars[-1]=replace(bars[-1],open=100,high=100.9,low=99.85,close=100.8)
            else:
                bars[-2]=replace(bars[-2],open=100.4,high=100.85,low=100.3,close=100.75)
                bars[-1]=replace(bars[-1],open=100.7,high=101.2,low=100.4,close=101.1)
        if side=='SELL':
            bars=[replace(b,open=200-b.open,high=200-b.low,low=200-b.high,close=200-b.close) for b in bars]
        series[tf]=CandleSeries(symbol,tf,bars,'test closed prices',now)
    return MultiTimeframeData(symbol,series,now)

def batch(now=NOW):
    return CalendarBatch((),verified=True,start=now-timedelta(hours=1),
                         end=now+timedelta(hours=1),fetched_at=now)

@pytest.mark.parametrize('symbol,group',FAMILIES)
@pytest.mark.parametrize('side',['BUY','SELL'])
def test_independent_closed_history_produces_symmetric_family_plan(symbol,group,side):
    plan=propose(snapshot(symbol,side),now=NOW)
    assert plan['accepted'], plan
    assert plan['side']==side
    assert plan['strategy_id']==VERSION+'_'+group
    assert plan['evidence']['net_rr']>=plan['evidence']['minimum_rr']
    assert plan['evidence']['target_source'].startswith('NEAREST_CONFIRMED')

@pytest.mark.parametrize('tf',list((Timeframe.M5,Timeframe.M15,Timeframe.H1)))
def test_each_required_timeframe_stale_is_rejected(tf):
    data=snapshot()
    old=replace(data.series[tf],candles=[replace(b,timestamp=b.timestamp-timedelta(hours=2)) for b in data.series[tf].candles])
    data=replace(data,series=dict(data.series,**{}))
    series=dict(data.series);series[tf]=old
    assert not propose(replace(data,series=series),now=NOW)['accepted']

def test_future_and_insufficient_history_rejected():
    data=snapshot()
    assert not propose(data,now=NOW-timedelta(minutes=1))['accepted']
    series=dict(data.series)
    series[Timeframe.M5]=replace(series[Timeframe.M5],candles=series[Timeframe.M5].candles[-10:])
    assert 'HISTORY_INSUFFICIENT' in propose(replace(data,series=series),now=NOW)['reason']

def test_recent_gap_rejected_even_with_fresh_last_bar():
    data=snapshot();series=dict(data.series)
    bars=list(series[Timeframe.M5].candles);del bars[-3]
    series[Timeframe.M5]=replace(series[Timeframe.M5],candles=bars)
    assert 'DATA_GAP' in propose(replace(data,series=series),now=NOW)['reason']

def test_cross_price_family_scale_error_rejected():
    data=snapshot();series=dict(data.series)
    series[Timeframe.H1]=replace(series[Timeframe.H1],candles=[
        replace(b,open=b.open*100,high=b.high*100,low=b.low*100,close=b.close*100)
        for b in series[Timeframe.H1].candles])
    assert 'PRICE_FAMILY' in propose(replace(data,series=series),now=NOW)['reason']

def test_no_target_is_never_replaced_by_fabricated_rr_multiple():
    data=snapshot();series=dict(data.series)
    for tf in (Timeframe.M15,Timeframe.H1):
        series[tf]=replace(series[tf],candles=[replace(b,high=max(b.open,b.close)+.01) for b in series[tf].candles])
    result=propose(replace(data,series=series),now=NOW)
    assert result['reason']=='STRATEGY_TARGET_STRUCTURE_UNAVAILABLE'

def test_nearest_obstacle_not_skipped_to_make_rr_pass():
    data=snapshot();series=dict(data.series);bars=list(series[Timeframe.M15].candles)
    bars[30]=replace(bars[30],high=100.9)
    series[Timeframe.M15]=replace(series[Timeframe.M15],candles=bars)
    result=propose(replace(data,series=series),now=NOW)
    assert result['reason']=='STRATEGY_NET_RR_BELOW_THRESHOLD'

def test_index_clock_tracks_us_dst_and_requires_all_opening_bars():
    for now in (datetime(2026,7,10,14,30,tzinfo=UTC), NOW):
        data=snapshot('NAS100',now=now)
        opening=opening_range('NAS100',data.get(Timeframe.M5).candles,now)
        assert opening is not None
        expected='13:30' if now.month==7 else '14:30'
        assert expected in opening['session_start']
        bars=list(data.get(Timeframe.M5).candles)
        bars=[b for b in bars if b.timestamp.isoformat()!=opening['session_start']]
        assert opening_range('NAS100',bars,now) is None

@pytest.mark.parametrize('symbol,group',FAMILIES)
def test_all_seven_agents_and_no_orders_when_opening_paper(monkeypatch,tmp_path,symbol,group):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    path=tmp_path/'main.db';journal=PaperJournal(path,team_lab=False)
    review=finalize_snapshot(snapshot(symbol),now=NOW,journal=journal,calendar_batch=batch(),news_sources_verified=True)
    assert review['paper_opened'], review
    assert len(review['findings'])==7
    assert all(f['passed'] for f in review['findings'])
    assert review['live_trading_allowed'] is False and review['ai_api_required'] is False
    with sqlite3.connect(path) as db:
        stored=json.loads(db.execute('SELECT review_json FROM v3_paper_trades').fetchone()[0])
        body=db.execute('SELECT body FROM v3_paper_notifications').fetchone()[0]
    assert stored['strategy_id']=='family_v2_'+group
    assert stored['entry_audit']['confidence_is_probability'] is False
    assert 'family_v2_'+group in body

@pytest.mark.parametrize('problem',['news','calendar','reference'])
def test_unverified_external_inputs_never_open(monkeypatch,tmp_path,problem):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','false' if problem=='reference' else 'true')
    j=PaperJournal(tmp_path/'main.db',team_lab=False)
    review=finalize_snapshot(snapshot(),now=NOW,journal=j,
            calendar_batch=None if problem=='calendar' else batch(),news_sources_verified=problem!='news')
    assert review['decision']=='WAIT' and not review['paper_opened']
    assert j.metrics()['sample']==0

def test_legacy_wait_does_not_prevent_independent_plan(monkeypatch,tmp_path):
    monkeypatch.setenv('V3_FAMILY_STRATEGIES_ENABLED','true')
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    monkeypatch.setenv('V2_TELEGRAM_ENABLED','false')
    monkeypatch.setattr(app,'datetime',Mock(now=Mock(return_value=NOW)))
    analysis=NS(asset='XAU/USD',decision=Decision.WAIT,setup_quality=SetupQuality.B,confidence=0)
    item=dict(analysis=analysis,snapshot=snapshot('XAU/USD'),profile=PROFILES['XAU/USD'])
    j=PaperJournal(tmp_path/'main.db',team_lab=False)
    result=app._paper_only_finalization([item],{'WAIT':0},{'B':0},provider=Mock(),
                journal=j,calendar_batch=batch(),news_sources_verified=True)
    assert result['paper_opened']==1
    payload=coverage_payload([PROFILES['XAU/USD']],[item],{},NOW)
    assert payload['assets']['XAU/USD']['decision']=='BUY'
    assert payload['assets']['XAU/USD']['legacy_decision']=='WAIT'
    assert payload['groups']['metals']['paper_opened']==1

def test_new_experiments_do_not_mix_with_historic_baseline(monkeypatch,tmp_path):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    path=tmp_path/'main.db';j=PaperJournal(path)
    result=finalize_snapshot(snapshot(),now=NOW,journal=j,calendar_batch=batch(),news_sources_verified=True)
    assert result['paper_opened']
    lab=AgentLab(path)
    assert lab.path('baseline',family_v2=True).exists()
    assert not lab.path('baseline').exists()
    report=lab.report()
    assert report['lanes']['baseline']['open']==0
    assert report['family_v2']['lanes']['baseline']['open']==1

def test_exact_full_history_success_rate_and_read_only_commands(tmp_path):
    path=tmp_path/'main.db';PaperJournal(path,team_lab=False)
    with sqlite3.connect(path) as db:
        for i,(status,value) in enumerate([('CLOSED',1.5),('CLOSED',-1),('CLOSED',0),
                                           ('OPEN',None),('AMBIGUOUS',None),('EXPIRED',None)]):
            review=dict(strategy_id='family_v2_forex' if i==0 else 'legacy_v3')
            db.execute("INSERT INTO v3_paper_trades(symbol,side,opened_at,entry,original_stop,stop,tp1,status,net_r,review_json) VALUES(?,?,?,?,?,?,?,?,?,?)",
                       ('EUR/USD','BUY',NOW.isoformat(),100,99,99,102,status,value,json.dumps(review)))
        stats=statistics(db)
    assert stats['ALL']['win_rate_pct']==50
    assert stats['ALL']['breakeven']==1
    assert stats['version:family_v2_forex']['wins']==1
    before=path.read_bytes()
    for command in ('/basari','/stratejiler','/durum'):
        text=status_text(path,command,now=NOW)
        assert 'PAPER' in text
        assert path.read_bytes()==before
    assert 'basari=50.00%' in status_text(path,'/basari',now=NOW)
    assert summarize([])['win_rate_pct'] is None

def test_two_consecutive_new_version_losses_pause_same_side(monkeypatch,tmp_path):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    j=PaperJournal(tmp_path/'main.db',team_lab=False)
    with sqlite3.connect(j.path) as db:
        for hours in (5,4):
            db.execute("INSERT INTO v3_paper_trades(symbol,side,opened_at,closed_at,entry,original_stop,stop,tp1,status,net_r,review_json) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                ('EUR/USD','BUY',(NOW-timedelta(hours=hours+1)).isoformat(),
                 (NOW-timedelta(hours=hours)).isoformat(),100,99,99,102,'CLOSED',-1,
                 json.dumps(dict(strategy_id='family_v2_forex'))))
    result=finalize_snapshot(snapshot(),now=NOW,journal=j,calendar_batch=batch(),news_sources_verified=True)
    assert not result['paper_opened']
    assert result['blockers']==['FAMILY_CONSECUTIVE_LOSS_PAUSE']

def test_full_report_matches_user_supplied_four_wins_fifteen_losses():
    values=[1.5,1.51,-1,-1,-1.02,1.76]+[-1]*4+[-1]*7+[2,-1]
    result=summarize(values)
    assert result['closed']==19 and result['wins']==4 and result['losses']==15
    assert result['win_rate_pct']==pytest.approx(21.0526315789)
    assert result['total_r']==pytest.approx(-8.25)

@pytest.mark.parametrize('symbol,group',[('NATGAS','energy'),('WTI','energy'),('XAG/USD','metals')])
def test_additional_commodity_profiles_use_correct_family(symbol,group):
    result=propose(snapshot(symbol),now=NOW)
    assert result['accepted'],result
    assert result['strategy_id']=='family_v2_'+group

def test_expansion_does_not_force_signal():
    data=snapshot();series=dict(data.series);bars=list(series[Timeframe.M5].candles)
    bars[-1]=replace(bars[-1],high=106,close=105)
    series[Timeframe.M5]=replace(series[Timeframe.M5],candles=bars)
    assert propose(replace(data,series=series),now=NOW)['reason']=='STRATEGY_EXPANSION_OR_CHASE'

def test_input_history_digest_and_notebook_keep_full_statistics(monkeypatch,tmp_path):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    j=PaperJournal(tmp_path/'main.db',team_lab=False)
    result=finalize_snapshot(snapshot(),now=NOW,journal=j,calendar_batch=batch(),news_sources_verified=True)
    assert result['paper_opened']
    assert len(result['entry_audit']['strategy_history']['5m'])==80
    assert len(result['entry_audit']['strategy_input_sha256'])==64
    text=j.export_notebook(now=NOW).read_text(encoding='utf-8-sig')
    assert 'TUM GECMIS BASARI RAPORU' in text
    assert 'family_v2_forex' in text

def test_recorded_plan_replays_and_detects_changed_inputs(monkeypatch,tmp_path):
    from tools.replay_family_plans import replay
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False)
    result=finalize_snapshot(snapshot(),now=NOW,journal=j,calendar_batch=batch(),news_sources_verified=True)
    assert result['paper_opened']
    before=path.read_bytes()
    assert replay(path)['verified']==1
    assert path.read_bytes()==before
    with sqlite3.connect(path) as db:
        row=db.execute('SELECT review_json FROM v3_paper_trades').fetchone()
        review=json.loads(row[0])
        review['entry_audit']['strategy_history']['5m'][0]['close']+=.001
        db.execute('UPDATE v3_paper_trades SET review_json=?',(json.dumps(review),))
    assert replay(path)['details'][0]['reason']=='INPUT_DIGEST_MISMATCH'

def test_all_48_profiles_have_an_explicit_supported_strategy_family():
    from market_analyst.market_groups import group_for
    assert len(PROFILES)==48
    for symbol in PROFILES:
        result=propose(snapshot(symbol),now=NOW)
        assert result['strategy_id']=='family_v2_'+group_for(symbol)
        assert result['reason']!='STRATEGY_GROUP_UNSUPPORTED'
