"""Market-family isolation, fair admission and all-universe diagnostic regressions."""
from datetime import UTC, datetime, timedelta
from dataclasses import replace
from types import SimpleNamespace as NS
from unittest.mock import Mock
import json
import sqlite3
import pytest
from market_analyst import market_groups as g
from market_analyst.assets import list_asset_profiles, get_asset_profile
from market_analyst.agents.core import Candidate
from market_analyst.agents.runtime import PaperJournal, CalendarBatch
from market_analyst.agents.supervisor import review_candidate
from market_analyst.agents import final_gate, reference_demo
from market_analyst.agents.notifications import paper_notification_text
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.models import Candle, Timeframe, Decision, SetupQuality, MarketRegime

NOW = datetime(2026,11,19,12,tzinfo=UTC)

def candidate(symbol='EUR/USD'):
    return Candidate(symbol,'BUY',100,99,103,99.98,100.02,regime='strong_trend',
        trend='bullish',atr=1,news_status='verified_clear',equity=1000,
        contract_value_per_price_unit=1,quantity_step=.01,minimum_quantity=.01,
        maximum_quantity=10,quantity_unit='DEMO_PRICE_UNIT',reference_only=True,confidence=80)

def snapshot(symbol='BRENT',age=60):
    series={}
    for tf,seconds in ((Timeframe.M5,300),(Timeframe.M15,900),(Timeframe.H1,3600)):
        end=NOW-timedelta(seconds=seconds+(age if tf==Timeframe.M5 else 0))
        bars=tuple(Candle(end-timedelta(seconds=seconds*(63-i)),100,101,99.5,100) for i in range(64))
        series[tf]=CandleSeries(symbol,tf,bars,'verified_fixture',NOW)
    return MultiTimeframeData(symbol,series,NOW)

def analysis(symbol='BRENT',confidence=80):
    return NS(asset=symbol,decision=Decision.BUY,confidence=confidence,
        setup_quality=SetupQuality.A_PLUS,regime=MarketRegime.STRONG_TREND,
        review_context={'timeframe_trends':{'1h':{'direction':'bullish'}}},
        trade_idea=NS(reference_price=100,entry_low=99.9,entry_high=100.1,
                      invalidation=99,targets=(103,),setup_atr=1))

def test_whole_universe_has_exact_group_without_metals_becoming_forex():
    profiles=list_asset_profiles()
    assert len(profiles)==48
    assert {g.group_for(p.symbol) for p in profiles}==set(g.GROUPS)
    assert g.group_for('XAU/USD')==g.group_for('XAG/USD')=='metals'
    assert g.group_for('BRENT')=='energy'
    assert g.group_for('NAS100')=='indices'

def test_round_robin_keeps_each_family_in_first_four_and_sorts_inside_it():
    symbols=['EUR/USD','GBP/USD','USD/JPY','XAU/USD','BRENT','NAS100']
    pending=[{'analysis':analysis(s,70+i)} for i,s in enumerate(symbols)]
    ordered=g.interleave_candidates(pending)
    assert [g.group_for(x['analysis'].asset) for x in ordered[:4]]==list(g.GROUPS)
    assert ordered[0]['analysis'].asset=='USD/JPY'
    assert len(ordered)==len(pending)

def test_waits_never_become_directional_due_to_partition():
    a=analysis('BRENT');a.decision=Decision.WAIT
    ordered=g.interleave_candidates([{'analysis':a}])
    assert ordered[0]['analysis'].decision==Decision.WAIT

def test_policy_can_tighten_but_cannot_lower_profile_rr_or_safety(monkeypatch):
    monkeypatch.setenv('V3_GROUP_METALS_MIN_RR','.1')
    monkeypatch.setenv('V3_GROUP_METALS_MIN_CONFIDENCE','1')
    monkeypatch.setenv('V3_GROUP_METALS_MAX_SPREAD_TO_STOP','100')
    p=g.group_policy('XAU/USD')
    assert p['minimum_rr']>=get_asset_profile('XAU/USD').minimum_rr
    assert p['minimum_confidence']==64 and p['maximum_spread_to_stop']==.15
    monkeypatch.setenv('V3_GROUP_METALS_MIN_CONFIDENCE','75')
    assert 'GROUP_CONFIDENCE_THRESHOLD' in g.group_blockers(candidate('XAU/USD'),analysis('XAU/USD',70))[0]

def test_forex_capacity_cannot_exhaust_other_groups(tmp_path):
    j=PaperJournal(tmp_path/'main.db',team_lab=False)
    for symbol in ('EUR/USD','GBP/USD'):
        c=candidate(symbol);assert j.open(c,review_candidate(c),NOW)
    c=candidate('USD/JPY')
    assert not j.open(c,review_candidate(c),NOW)
    assert j.last_admission_reason=='GROUP_PORTFOLIO_LIMIT'
    for symbol in ('XAU/USD','BRENT','NAS100'):
        c=candidate(symbol);assert j.open(c,review_candidate(c),NOW)
    assert j.metrics()['open']==5
    c=candidate('WTI')
    assert not j.open(c,review_candidate(c),NOW)
    assert j.last_admission_reason=='PAPER_PORTFOLIO_LIMIT'

def test_group_results_keep_open_ambiguous_and_closed_separate(tmp_path):
    j=PaperJournal(tmp_path/'main.db',team_lab=False)
    for symbol in ('EUR/USD','XAU/USD'):
        c=candidate(symbol);assert j.open(c,review_candidate(c),NOW)
    j.observe('EUR/USD',(Candle(NOW+timedelta(minutes=5),100,104,100,103),),NOW+timedelta(minutes=10))
    m=j.group_metrics()
    assert m['forex']['closed']==m['forex']['wins']==1
    assert m['metals']['open']==1 and m['metals']['total_r']==0
    assert m['energy']['closed']==0

def test_group_label_preserves_paper_warning():
    c=candidate('BRENT');text=paper_notification_text(c,review_candidate(c),trade_id=1)
    assert 'Grup: ENERJI' in text
    assert 'PAPER' in text and 'broker lotu' in text

def test_coverage_includes_every_missing_asset_and_exact_final_blocker():
    profiles=list_asset_profiles()
    item=dict(profile=get_asset_profile('BRENT'),analysis=analysis(),snapshot=snapshot(age=601),
              v3_group_result={'blockers':['REFERENCE_CANDLE_NOT_CURRENT'],
                               'reference_diagnostics':{'close_age_seconds':601}})
    report=g.coverage_payload(profiles,[item],{'WTI':'provider outage'},NOW)
    assert len(report['assets'])==48
    assert report['assets']['BRENT']['blockers']==['REFERENCE_CANDLE_NOT_CURRENT']
    assert report['assets']['WTI']['blockers']==['DATA_UNAVAILABLE']
    assert report['assets']['XAU/USD']['blockers']==['ANALYSIS_NOT_RECORDED']
    assert report['groups']['energy']['data_issues']==3
    assert report['signal_quota'] is False

def test_scan_retention_does_not_delete_positions(tmp_path):
    j=PaperJournal(tmp_path/'main.db',team_lab=False)
    c=candidate();j.open(c,review_candidate(c),NOW)
    j.record_group_scan([],[],{},NOW-timedelta(days=6))
    j.record_group_scan([],[],{},NOW)
    with sqlite3.connect(j.path) as db:
        assert db.execute('SELECT count(*) FROM v3_market_group_scans').fetchone()[0]==1
        assert db.execute('SELECT count(*) FROM v3_paper_trades').fetchone()[0]==1

def test_stale_reference_reports_age_and_source_without_relaxing_gate(tmp_path,monkeypatch):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    monkeypatch.setattr(final_gate,'assess_signal_safety',lambda _:NS(passed=True,hard_blockers=(),soft_flags=()))
    j=PaperJournal(tmp_path/'main.db',team_lab=False)
    r=final_gate.finalize_candidate(analysis(),None,now=NOW,journal=j,snapshot=snapshot(age=601))
    assert r['blockers']==['REFERENCE_CANDLE_NOT_CURRENT']
    assert r['reference_diagnostics']['close_age_seconds']==601
    assert r['reference_diagnostics']['source']=='verified_fixture'
    assert r['market_group']=='energy'
    assert j.metrics()['open']==0

def test_current_reference_does_not_trigger_provider_http():
    provider=NS(refresh_m5=Mock())
    s=snapshot()
    out,report=g.repair_reference_snapshot(get_asset_profile('BRENT'),provider,s,NOW,{})
    assert out is s and report['status']=='NOT_NEEDED'
    provider.refresh_m5.assert_not_called()

def test_failed_refresh_is_not_called_fresh_or_spliced():
    provider=NS(refresh_m5=Mock(return_value={'updated':()}))
    s=snapshot(age=601)
    out,report=g.repair_reference_snapshot(get_asset_profile('BRENT'),provider,s,NOW,{})
    assert out is s and report['status']=='PROVIDER_REFRESH_NOT_CONFIRMED'

def test_successful_refresh_rebuilds_snapshot_before_analysis(monkeypatch):
    import market_analyst.runner as runner
    provider=NS(refresh_m5=Mock(return_value={'updated':('BRENT',)}))
    fresh=snapshot();old=snapshot(age=601)
    build=Mock(return_value=fresh);monkeypatch.setattr(runner,'build_provider_snapshot',build)
    out,report=g.repair_reference_snapshot(get_asset_profile('BRENT'),provider,old,NOW,{})
    assert out is fresh and report['status']=='REFRESHED'
    assert build.call_args.kwargs['timeframes']==tuple(old.series)

def test_refresh_budget_is_per_family():
    provider=NS(refresh_m5=Mock(return_value={'updated':()}))
    s=snapshot(age=601)
    out,report=g.repair_reference_snapshot(get_asset_profile('BRENT'),provider,s,NOW,{'energy':2})
    assert out is s and report['status']=='GROUP_REFRESH_BUDGET_WAIT'
    provider.refresh_m5.assert_not_called()

def test_legacy_ai_wording_is_not_repeated_as_a_live_requirement():
    assert g.reason_text(['CHASE_RSI: zorunlu AI incelemesi'])=='Ajan kontrolu: CHASE_RSI'

