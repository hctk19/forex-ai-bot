"""Actual UTC history, strict FX display scaling, continuity and bounded repairs."""
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import Mock,patch
from dataclasses import replace
import unittest,os
from market_analyst.forex_history import repair,recent_valid
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.models import Candle,Timeframe
from market_analyst.scan_health import enrich

NOW=datetime(2026,11,25,10,12,tzinfo=UTC)
def bars(end,count,seconds,price=1.15):
    return tuple(Candle(end-timedelta(seconds=seconds*(count-1-i)),price,price+.001,price-.001,price)
                 for i in range(count))

class ForexHistory(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=CommodityCandleStore(database_url='',sqlite_path=Path(self.tmp.name)/'candles.db')
        self.ig=NS(configured=True,candle_store=self.store,repair_intraday_gap=Mock())
        self.router=NS(ig=self.ig)
        self.env=patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED='true'))
        self.env.start();self.addCleanup(self.env.stop)
        self.end=datetime(2026,11,25,10,5,tzinfo=UTC)
    def seed(self,price=1.15,missing=False,forming=False):
        source=list(bars(self.end,60,300,price))
        if missing:source.pop(-3)
        if forming:source.append(replace(source[-1],timestamp=self.end+timedelta(minutes=5)))
        self.store.upsert('EUR/USD',Timeframe.M5,source,source='IG_REST')
        return source
    def native(self,tf):
        secs={Timeframe.M5:300,Timeframe.M15:900,Timeframe.H1:3600}[tf]
        end=datetime(2026,11,25,5,0,tzinfo=UTC)
        return bars(end,260,secs)
    def test_all_three_timeframes_repaired_from_one_canonical_m5_family(self):
        self.seed()
        for tf,sec in ((Timeframe.M5,300),(Timeframe.M15,900),(Timeframe.H1,3600)):
            got,ok=repair(self.router,'EUR/USD',tf,self.native(tf),260,now=NOW)
            self.assertTrue(ok,tf);self.assertEqual(len(got),260)
            self.assertTrue(recent_valid(got,sec,NOW))
        self.ig.repair_intraday_gap.assert_not_called()
    def test_hourly_broker_tail_bootstraps_without_hours_of_live_m5_history(self):
        def hourly(*a,**k):
            self.store.upsert('EUR/USD',Timeframe.H1,
                bars(datetime(2026,11,25,9,0,tzinfo=UTC),6,3600),source='IG_REST')
        self.ig.repair_hourly_tail=Mock(side_effect=hourly)
        got,ok=repair(self.router,'EUR/USD',Timeframe.H1,self.native(Timeframe.H1),260,now=NOW)
        self.assertTrue(ok);self.assertTrue(recent_valid(got,3600,NOW))
        self.ig.repair_hourly_tail.assert_called_once()
        self.ig.repair_intraday_gap.assert_not_called()
    def test_documented_point_display_scale_is_normalized_without_retimestamp(self):
        source=self.seed(price=11500)
        got,ok=repair(self.router,'EUR/USD',Timeframe.M5,self.native(Timeframe.M5),260,now=NOW)
        self.assertTrue(ok);self.assertAlmostEqual(got[-1].close,1.15)
        self.assertEqual(got[-1].timestamp,source[-1].timestamp)
    def test_wrong_price_family_does_not_change_native_history(self):
        self.seed(price=2.3);native=self.native(Timeframe.M5)
        got,ok=repair(self.router,'EUR/USD',Timeframe.M5,native,260,now=NOW)
        self.assertFalse(ok);self.assertEqual(got,native)
    def test_missing_or_forming_bars_are_not_synthesized(self):
        for kw in (dict(missing=True),dict(forming=True)):
            self.seed(**kw)
            got,ok=repair(self.router,'EUR/USD',Timeframe.M5,self.native(Timeframe.M5),260,now=NOW)
            self.assertFalse(ok)
    def test_eight_call_scan_budget_cannot_be_exceeded(self):
        self.router._forex_repairs_this_scan=8
        repair(self.router,'EUR/USD',Timeframe.M5,self.native(Timeframe.M5),260,now=NOW)
        self.ig.repair_intraday_gap.assert_not_called()
    def test_one_missing_symbol_is_requested_once_shared_across_timeframes(self):
        for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1):
            repair(self.router,'EUR/USD',tf,self.native(tf),260,now=NOW)
        self.ig.repair_intraday_gap.assert_called_once()
    def test_good_native_series_keeps_zero_http_fast_path(self):
        native=bars(self.end,260,300)
        got,ok=repair(self.router,'EUR/USD',Timeframe.M5,native,260,now=NOW)
        self.assertFalse(ok);self.assertEqual(got,native)
        self.ig.repair_intraday_gap.assert_not_called()
    def test_inactive_feature_does_not_change_legacy_history(self):
        self.seed()
        with patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED='false')):
            got,ok=repair(self.router,'EUR/USD',Timeframe.M5,self.native(Timeframe.M5),260,now=NOW)
        self.assertFalse(ok)
    def test_health_report_does_not_issue_thirty_three_fx_metadata_requests(self):
        class IG:
            def _request(self,*a,**k):raise AssertionError('No extra FX metadata requests')
        payload=dict(assets={symbol:dict(health={}) for symbol in ('EUR/USD','GBP/USD','USD/JPY')})
        result=enrich(payload,IG(),NOW)
        self.assertEqual(result['data_coverage']['unresolved_data'],3)

class SplitRepairIntegration(unittest.TestCase):
    setUp=ForexHistory.setUp
    seed=ForexHistory.seed
    native=ForexHistory.native
    def split(self):
        from market_analyst.analysis_split import QuotaAnalysisSplit
        td=NS(cache_path=Path(self.tmp.name)/'td.db')
        yf=NS(get_completed_candles=Mock(side_effect=lambda symbol,tf,limit,**kw:self.native(tf)),
              freshness_metadata=Mock(return_value={'data_fresh':False}))
        self.router.twelve_data=td;self.router.yfinance=yf;self.router._effective_sources={}
        return QuotaAnalysisSplit(self.router,clock=lambda:NOW)
    def test_split_repairs_all_primary_frames_and_reports_selected_tail_freshness(self):
        self.seed();split=self.split()
        for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1):
            got=split.get('EUR/USD',tf,260)
            self.assertEqual(len(got),260)
            self.assertEqual(self.router._effective_sources[('EUR/USD',tf)],'ig_forex_yfinance_backfill')
            meta=split.freshness('EUR/USD',tf,260)
            self.assertTrue(meta['data_fresh'])
            self.assertEqual(meta['history_backfill_source'],'YAHOO')
        self.ig.repair_intraday_gap.assert_not_called()
    def test_split_price_mismatch_cannot_be_reported_as_current(self):
        self.seed(price=2.3);split=self.split()
        got=split.get('EUR/USD',Timeframe.M5,260)
        self.assertEqual(got,self.native(Timeframe.M5))
        self.assertFalse(split.freshness('EUR/USD',Timeframe.M5,260)['data_fresh'])
    def test_split_freshness_expires_after_repair_without_new_bars(self):
        self.seed();split=self.split();split.get('EUR/USD',Timeframe.M5,260)
        split.clock=lambda:NOW+timedelta(minutes=10)
        self.assertFalse(split.freshness('EUR/USD',Timeframe.M5,260)['data_fresh'])

class HourlyWarmupPriority(unittest.TestCase):
    setUp=ForexHistory.setUp
    native=ForexHistory.native
    def test_real_hourly_prewarm_reuses_existing_eight_call_budget(self):
        from market_analyst.analysis_split import QuotaAnalysisSplit
        from market_analyst.assets import PROFILES
        self.router.twelve_data=NS(cache_path=Path(self.tmp.name)/'td.db')
        self.router.yfinance=NS(cached_candles=Mock(return_value=self.native(Timeframe.H1)))
        def seed_hourly(symbol,**kw):
            self.store.upsert(symbol,Timeframe.H1,
                bars(datetime(2026,11,25,9,0,tzinfo=UTC),6,3600),source='IG_REST')
        self.ig.repair_hourly_tail=Mock(side_effect=seed_hourly)
        split=QuotaAnalysisSplit(self.router,clock=lambda:NOW)
        split.warm_hourly_repairs({s:{} for s in PROFILES})
        self.assertEqual(self.ig.repair_hourly_tail.call_count,8)
        first={c.args[0] for c in self.ig.repair_hourly_tail.call_args_list}
        self.assertEqual(len(first),8)
        self.assertEqual(self.router._forex_repairs_this_scan,8)
        # The main analysis cannot spend another repair allowance in this scan.
        split.warm_hourly_repairs({s:{} for s in PROFILES})
        self.assertEqual(self.ig.repair_hourly_tail.call_count,8)
        # Next scan rotates and fills other instruments, retaining actual old repairs.
        self.router._forex_repairs_this_scan=0;split.clock=lambda:NOW+timedelta(minutes=5)
        split.warm_hourly_repairs({s:{} for s in PROFILES})
        self.assertEqual(self.ig.repair_hourly_tail.call_count,16)
        all_symbols={c.args[0] for c in self.ig.repair_hourly_tail.call_args_list}
        self.assertEqual(len(all_symbols),16)

class ExistingBrokerBatchHealth(unittest.TestCase):
    def test_closed_energy_uses_verified_batch_without_rest_and_stays_distinct(self):
        class IG:
            def _request(self,*a,**k):raise AssertionError('Unexpected broker status HTTP')
        ig=IG();ig._paper_quote_cache=NS(quotes={'BRENT':dict(received_at=NOW.isoformat(),market_status='EDITS_ONLY',new_entry_allowed=False)})
        result=enrich(dict(assets={'BRENT':dict(health={})}),NS(ig=ig),NOW)
        self.assertEqual(result['data_coverage']['broker_closed'],1)
        self.assertEqual(result['data_coverage']['current_data'],0)
        self.assertTrue(result['data_coverage']['all_resolved'])
        self.assertFalse(result['data_coverage']['all_current'])
    def test_active_broker_quote_does_not_make_missing_candles_fresh(self):
        ig=NS(_paper_quote_cache=NS(quotes={'NAS100':dict(received_at=NOW.isoformat(),market_status='TRADEABLE',new_entry_allowed=True)}))
        result=enrich(dict(assets={'NAS100':dict(health={})}),NS(ig=ig),NOW)
        self.assertEqual(result['data_coverage']['unresolved_data'],1)
        self.assertFalse(result['data_coverage']['all_resolved'])

if __name__=='__main__':unittest.main()


