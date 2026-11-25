"""Complete current Yahoo M15 buckets plus real older M15 seed; no candle inventions."""
from datetime import UTC,datetime,timedelta
from unittest.mock import patch
from types import SimpleNamespace as NS
import unittest,os
from market_analyst.models import Candle,Timeframe
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.market_groups import refresh_scan_order,group_for
from market_analyst.assets import list_asset_profiles

NOW=datetime(2026,11,25,10,46,tzinfo=UTC)
class Clock(datetime):
    @classmethod
    def now(cls,tz=None):return NOW if tz else NOW.replace(tzinfo=None)
def bar(at,p=1.15):return Candle(at,p,p+.001,p-.001,p)

class PartialM15History(unittest.TestCase):
    def setUp(self):
        self.native=tuple(bar(datetime(2026,11,25,7,45,tzinfo=UTC)-timedelta(minutes=15*(259-i))) for i in range(260))
        self.source=tuple(bar(datetime(2026,11,25,7,45,tzinfo=UTC)+timedelta(minutes=5*i)) for i in range(3))
        self.source+=tuple(bar(datetime(2026,11,25,10,0,tzinfo=UTC)+timedelta(minutes=5*i)) for i in range(9))
        self.router=object.__new__(HybridMarketDataProvider)
        self.router.yfinance=NS(get_completed_candles=lambda *a,**k:self.source)
        self.router._derived_series={}
    def run_repair(self,enabled=True):
        with patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED='true' if enabled else 'false')),patch('market_analyst.market_data.datetime',Clock):
            return self.router._repair_stale_yfinance_m15('EUR/USD',self.native,260)
    def test_real_old_m15_seed_and_three_exact_current_buckets_preserve_260_rows(self):
        got,ok=self.run_repair()
        self.assertTrue(ok);self.assertEqual(len(got),260)
        self.assertEqual(got[-1].timestamp,datetime(2026,11,25,10,30,tzinfo=UTC))
        self.assertTrue(all(b.timestamp in {x.timestamp for x in self.native}|{x.timestamp for x in self.source} for b in got))
    def test_current_timestamp_with_recent_gap_is_repaired_from_real_buckets(self):
        self.native=self.native[:-1]+(bar(datetime(2026,11,25,10,30,tzinfo=UTC)),)
        got,ok=self.run_repair()
        self.assertTrue(ok)
        self.assertEqual([b.timestamp for b in got[-3:]],[datetime(2026,11,25,10,m,tzinfo=UTC) for m in (0,15,30)])
    def test_missing_current_m5_constituent_does_not_create_m15_bar(self):
        self.source=self.source[:-1]
        got,ok=self.run_repair()
        self.assertFalse(ok);self.assertEqual(got,self.native)
    def test_wrong_price_family_cannot_be_used_as_current_tail(self):
        self.source=tuple(bar(b.timestamp,2.3) for b in self.source)
        got,ok=self.run_repair()
        self.assertFalse(ok)
    def test_legacy_mode_keeps_original_full_resampled_history_requirement(self):
        got,ok=self.run_repair(False)
        self.assertFalse(ok)
    def test_five_retry_waves_cover_all_thirty_three_fx_pairs(self):
        profiles=list_asset_profiles();seen=set()
        for i in range(5):
            with patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED='true')):
                order=refresh_scan_order(profiles,NOW+timedelta(minutes=5*i))
            fx=[p.symbol for p in order if group_for(p.symbol)=='forex']
            seen.update(fx[:8])
            self.assertEqual(len(order),48)
        self.assertEqual(len(seen),33)

if __name__=='__main__':unittest.main()
