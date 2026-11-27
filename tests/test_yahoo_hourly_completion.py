"""Same-feed H1 recovery uses exact M5 observations, preserving history and quotas."""
from datetime import UTC,datetime,timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock,patch
from types import SimpleNamespace as NS
import unittest
from market_analyst.models import Candle,Timeframe
from market_analyst.forex_history import complete_yahoo_hourly,recent_valid
from market_analyst.yfinance_provider import YFinanceProvider

NOW=datetime(2026,11,27,0,18,tzinfo=UTC)
def bars(end,count,seconds,price=1.15):
    return tuple(Candle(end-timedelta(seconds=seconds*(count-1-i)),price,price+.0002,price-.0002,price)
                 for i in range(count))
def native(count=260):return bars(NOW.replace(day=26,hour=22,minute=0),count,3600)
def m5():return bars(NOW.replace(minute=10),260,300)

class HourlyCompletion(unittest.TestCase):
    def test_complete_closed_groups_repair_hourly_without_losing_history(self):
        got,ok=complete_yahoo_hourly('EUR/USD',native(),m5(),NOW)
        self.assertTrue(ok);self.assertEqual(len(got),260)
        self.assertEqual(got[-1].timestamp,NOW.replace(day=26,hour=23,minute=0))
        self.assertTrue(recent_valid(got,3600,NOW))
        self.assertEqual(got[0],native()[1])
    def test_missing_m5_in_latest_closed_hour_cannot_be_filled(self):
        source=tuple(b for b in m5() if b.timestamp!=NOW.replace(day=26,hour=23,minute=35))
        got,ok=complete_yahoo_hourly('EUR/USD',native(),source,NOW)
        self.assertFalse(ok);self.assertEqual(got,native())
    def test_valid_native_hour_is_preserved_when_older_m5_group_is_incomplete(self):
        source=tuple(b for b in m5() if b.timestamp!=NOW.replace(day=26,hour=22,minute=35))
        got,ok=complete_yahoo_hourly('EUR/USD',native(),source,NOW)
        self.assertTrue(ok);self.assertTrue(recent_valid(got,3600,NOW))
        original={b.timestamp:b for b in native()}
        self.assertIn(original[NOW.replace(day=26,hour=22,minute=0)],got)
    def test_forming_hour_is_never_promoted(self):
        got,ok=complete_yahoo_hourly('EUR/USD',native(),m5(),NOW)
        self.assertTrue(ok);self.assertLess(got[-1].timestamp+timedelta(hours=1),NOW)
    def test_price_family_mismatch_rejected(self):
        source=bars(NOW.replace(minute=10),260,300,2.3)
        self.assertFalse(complete_yahoo_hourly('EUR/USD',native(),source,NOW)[1])
    def test_non_fx_and_no_overlap_are_not_repaired(self):
        self.assertFalse(complete_yahoo_hourly('NAS100',native(),m5(),NOW)[1])
        old=bars(NOW-timedelta(days=20),260,3600)
        self.assertFalse(complete_yahoo_hourly('EUR/USD',old,m5(),NOW)[1])
    def test_real_provider_recovers_primary_and_h4_from_cache_without_http(self):
        with TemporaryDirectory() as tmp,patch('market_analyst.yfinance_provider.datetime',wraps=datetime) as clock:
            clock.now.return_value=NOW
            provider=YFinanceProvider(cache_path=Path(tmp)/'yf.db')
            provider._split_request_guard=Mock(side_effect=AssertionError('No download budget may be spent'))
            provider._download=Mock(side_effect=AssertionError('No HTTP'))
            provider._download_batch=Mock(side_effect=AssertionError('No HTTP'))
            provider._write_cache('EUR/USD',Timeframe.H1,2000,native(2000))
            provider._write_cache('EUR/USD',Timeframe.M5,260,m5())
            got=provider.get_completed_candles('EUR/USD',Timeframe.H1,260)
            self.assertTrue(recent_valid(got,3600,NOW))
            self.assertTrue(provider.freshness_metadata('EUR/USD',Timeframe.H1,260)['data_fresh'])
            higher=provider.get_completed_candles('EUR/USD',Timeframe.H4,260)
            self.assertEqual(len(higher),260)
            self.assertEqual(higher[-1].timestamp,NOW.replace(day=26,hour=20,minute=0))
            provider._download.assert_not_called();provider._download_batch.assert_not_called()
            provider._split_request_guard.assert_not_called()

if __name__=='__main__':unittest.main()
