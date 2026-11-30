"""Research reaches eight roles without manufacturing trade approvals or samples."""
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch
from dataclasses import replace
import json,sqlite3,unittest
from market_analyst.agent_research import record,report,ROLES
from market_analyst.scan_health import enrich
from market_analyst.instrument_strategies import _pattern
from market_analyst.models import Candle,Timeframe

NOW=datetime(2026,11,25,10,0,tzinfo=UTC)

class ResearchMeetings(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:');self.addCleanup(self.db.close)
    def review(self,**kwargs):
        r=dict(symbol='EUR/USD',strategy_id='instrument_v1_EURUSD_r2',decision='WAIT',
            paper_opened=False,blockers=['INSTRUMENT_SETUPS_NOT_CONFIRMED'],findings=[],
            strategy_evidence=dict(reference_candle_at='2026-11-25T09:55:00+00:00',
                closest_model='break_retest',checks=dict(retest=False,hold_level=True)))
        r.update(kwargs);return r
    def test_early_wait_reaches_eight_research_roles_without_claiming_trade_reviews(self):
        r=self.review();p=record(self.db,r,NOW)
        self.assertEqual([a['agent'] for a in p['agents']],list(ROLES))
        self.assertEqual(p['agents'][3]['status'],'DEFERRED')
        self.assertEqual(r['findings'],[])
        self.assertFalse(r['paper_opened'])
        self.assertEqual(p['task']['owner'],'strategy')
        self.assertIn('retest',p['task']['failed_checks'])
    def test_same_bar_is_not_counted_again_on_repeated_scans(self):
        record(self.db,self.review(),NOW)
        p=record(self.db,self.review(),NOW+timedelta(minutes=1))
        self.assertEqual(p['unique_candle_observations'],1)
        self.assertEqual(p['task']['closed_validation_sample'],0)
    def test_missing_bar_never_creates_a_synthetic_observation(self):
        p=record(self.db,self.review(strategy_evidence={}),NOW)
        self.assertEqual(p['unique_candle_observations'],0)
    def test_news_blocker_is_assigned_to_actual_owner(self):
        p=record(self.db,self.review(blockers=['NEWS_STATUS_UNVERIFIED']),NOW)
        self.assertEqual(p['task']['owner'],'macro_news')
        self.assertFalse(p['automatic_policy_promotion'])
    def test_closed_market_is_not_assigned_to_strategy_loosening(self):
        p=record(self.db,self.review(blockers=['BROKER_CLOSED']),NOW)
        self.assertEqual(p['task']['owner'],'market_scanner')
        self.assertIn('BROKER_OPEN',p['task']['acceptance'])
    def test_real_findings_remain_veto_and_visible(self):
        p=record(self.db,self.review(findings=[dict(agent='execution',passed=False,
            reason='SPREAD_TOO_LARGE_RELATIVE_TO_STOP',metrics={})]),NOW)
        execution=next(a for a in p['agents'] if a['agent']=='execution')
        self.assertEqual(execution['status'],'VETO')
        self.assertIn('execution=VETO','\n'.join(report(self.db)))
    def test_old_notes_expire_without_deleting_trade_history(self):
        self.db.execute('CREATE TABLE v3_paper_trades(symbol,status,net_r,review_json)')
        self.db.execute('INSERT INTO v3_paper_trades VALUES(?,?,?,?)',
            ('EUR/USD','CLOSED',1.5,json.dumps(dict(strategy_id='old_version'))))
        record(self.db,self.review(),NOW)
        p=record(self.db,self.review(),NOW+timedelta(days=6))
        self.assertEqual(p['task']['closed_validation_sample'],0)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM v3_paper_trades').fetchone()[0],1)

class HealthCoverage(unittest.TestCase):
    class IG:
        def __init__(self,status):self.status=status;self.calls=0
        def discover_market(self,s):return NS(ig_epic='PUBLIC.EPIC')
        def _request(self,*a,**k):self.calls+=1;return dict(snapshot=dict(marketStatus=self.status))
    def test_closed_is_explicitly_not_fresh_or_all_current(self):
        p=enrich(dict(assets={'BRENT':dict(health={})}),self.IG('EDITS_ONLY'),NOW)
        self.assertEqual(p['data_coverage']['broker_closed'],1)
        self.assertFalse(p['data_coverage']['all_current'])
        self.assertFalse(p['assets']['BRENT']['data_ready'])
    def test_offline_or_unknown_are_unresolved_faults(self):
        for status in ('OFFLINE','UNKNOWN','TRADEABLE'):
            p=enrich(dict(assets={'BRENT':dict(health={})}),self.IG(status),NOW)
            self.assertEqual(p['data_coverage']['unresolved_data'],1)
    def test_current_three_timeframes_do_not_trigger_extra_network(self):
        ig=self.IG('TRADEABLE')
        h={tf:dict(available=True,fresh=True,valid=True) for tf in ('5m','15m','1h')}
        p=enrich(dict(assets={'BRENT':dict(health=h)}),ig,NOW)
        self.assertTrue(p['data_coverage']['all_current']);self.assertEqual(ig.calls,0)
    def test_state_cache_rechecks_after_five_minutes(self):
        ig=self.IG('EDITS_ONLY')
        for seconds in (0,60,301):
            enrich(dict(assets={'BRENT':dict(health={})}),ig,NOW+timedelta(seconds=seconds))
        self.assertEqual(ig.calls,2)

class RetestWindows(unittest.TestCase):
    def history(self,side=1,failed_hold=False):
        bars=[]
        for i in range(20):
            values=(100,100.3,99.8,100.1)
            if i>=15:values=[(100.1,101.1,100,101),(101,101.4,100.8,101.2),
                (101,101.1,100.25,100.8),(100.8,101.1,100.5,100.9),
                (100.95,101.5,100.8,101.4)][i-15]
            b=Candle(NOW-timedelta(minutes=(20-i)*5),*values)
            if failed_hold and i==18:b=replace(b,close=100.2,low=100.1)
            if side==-1:b=replace(b,open=200-b.open,high=200-b.low,low=200-b.high,close=200-b.close)
            bars.append(b)
        return {tf:bars for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1)}
    def test_multi_bar_retest_accepts_real_break_hold_and_later_trigger_both_directions(self):
        p=NS(minimum_body=.4,minimum_efficiency=.2,breakout_lookback=6,pullback_lookback=6)
        for side in (1,-1):
            with patch('market_analyst.instrument_strategies.trend',return_value=side),patch('market_analyst.instrument_strategies.efficiency',return_value=.5):
                got=_pattern('break_retest',p,self.history(side),side,1,NOW)
            self.assertTrue(all(got['checks'].values()),got)
            self.assertGreaterEqual(got['breakout_age_bars'],4)
            self.assertLess(got['breakout_candle_at'],got['retest_candle_at'])
    def test_failed_hold_cannot_be_rescued_by_a_later_green_candle(self):
        p=NS(minimum_body=.4,minimum_efficiency=.2,breakout_lookback=6,pullback_lookback=6)
        with patch('market_analyst.instrument_strategies.trend',return_value=1),patch('market_analyst.instrument_strategies.efficiency',return_value=.5):
            got=_pattern('break_retest',p,self.history(failed_hold=True),1,1,NOW)
        self.assertFalse(all(got['checks'].values()),got)

class ScanPhase(unittest.TestCase):
    def test_instrument_scan_aligns_after_completed_m5_instead_of_crossing_boundary(self):
        import os
        from market_analyst.app import _scheduled_scan_wait
        with patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED='true')):
            self.assertEqual(_scheduled_scan_wait(300,45,NOW+timedelta(seconds=40)),275)
            self.assertEqual(_scheduled_scan_wait(300,45,NOW-timedelta(seconds=10)),25)
    def test_legacy_or_custom_interval_retains_existing_cadence(self):
        import os
        from market_analyst.app import _scheduled_scan_wait
        with patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED='false')):
            self.assertEqual(_scheduled_scan_wait(300,45,NOW),255)
        with patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED='true')):
            self.assertEqual(_scheduled_scan_wait(60,20,NOW),40)

if __name__=='__main__':unittest.main()


