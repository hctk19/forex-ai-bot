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

if __name__=='__main__':unittest.main()

