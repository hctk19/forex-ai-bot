import unittest
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
from unittest.mock import patch
from market_analyst.models import Candle,Timeframe
from market_analyst.candle_health import series_health
from market_analyst import broker_h1_calendar as calendar

NOW=datetime(2026,12,1,0,5,tzinfo=UTC)

def series(now=NOW,missing=(),symbol='XAU/USD',provider='ig'):
    end=now.replace(minute=0,second=0,microsecond=0)
    bars=[Candle(end-timedelta(hours=64-i),100,102,99,101) for i in range(64)]
    return NS(symbol=symbol,timeframe=Timeframe.H1,provider=provider,candles=tuple(b for b in bars if b.timestamp not in missing))

class DocumentedSessions(unittest.TestCase):
    def setUp(self):
        self.registry=patch.object(calendar,'_OBSERVED',{});self.registry.start();self.addCleanup(self.registry.stop)
    def allow(self,symbol='XAU/USD',now=NOW,status='TRADEABLE',epic=None):
        calendar.observe(symbol,epic or calendar.EPICS[symbol],status,now-timedelta(seconds=10))
    def test_closed_daily_hour_does_not_block_three_following_h1_bars(self):
        self.allow();data=series(missing=(datetime(2026,11,30,22,tzinfo=UTC),))
        result=series_health(data,data.symbol,Timeframe.H1,NOW)
        self.assertTrue(result['valid']);self.assertEqual(result['scheduled_closed_gaps'][0]['closed_hours'],1)
    def test_missing_active_hour_remains_blocked(self):
        self.allow('WTI');data=series(symbol='WTI',missing=(datetime(2026,11,30,21,tzinfo=UTC),datetime(2026,11,30,22,tzinfo=UTC)))
        self.assertEqual(series_health(data,data.symbol,Timeframe.H1,NOW)['reason'],'STRATEGY_RECENT_DATA_GAP_1h')
    def test_reopened_market_uses_last_actually_completed_tradable_hour(self):
        now=datetime(2026,11,30,23,5,tzinfo=UTC);self.allow(now=now)
        data=series(now=now,missing=(datetime(2026,11,30,22,tzinfo=UTC),))
        result=series_health(data,data.symbol,Timeframe.H1,now)
        self.assertTrue(result['valid']);self.assertGreater(result['close_age_seconds'],3600)
        self.assertEqual(result['expected_completed_hour'],'2026-11-30T21:00:00+00:00')
    def test_wrong_epic_stale_status_or_non_ig_source_cannot_enable_exemptions(self):
        data=series(missing=(datetime(2026,11,30,22,tzinfo=UTC),))
        for args in (dict(epic='DIFFERENT'),dict(now=NOW-timedelta(minutes=6)),dict(status='EDITS_ONLY')):
            calendar._OBSERVED.clear();self.allow(**args)
            self.assertFalse(series_health(data,data.symbol,Timeframe.H1,NOW)['valid'])
        self.allow();data.provider='yfinance'
        self.assertFalse(series_health(data,data.symbol,Timeframe.H1,NOW)['valid'])
    def test_real_closed_slot_contradiction_disables_the_default_calendar(self):
        self.allow();data=series(missing=(datetime(2026,11,30,21,tzinfo=UTC),))
        self.assertFalse(series_health(data,data.symbol,Timeframe.H1,NOW)['valid'])
        self.assertNotIn('session_calendar',series_health(data,data.symbol,Timeframe.H1,NOW))
    def test_weekend_closure_does_not_turn_closed_market_into_fresh_entry_data(self):
        now=datetime(2026,11,29,23,5,tzinfo=UTC);self.allow(now=now)
        data=series(now=datetime(2026,11,27,22,tzinfo=UTC))
        self.assertTrue(series_health(data,data.symbol,Timeframe.H1,now)['valid'])
        self.allow(now=now,status='EDITS_ONLY')
        self.assertFalse(series_health(data,data.symbol,Timeframe.H1,now)['fresh'])
    def test_normal_summer_clock_and_us_uk_mismatch_weeks(self):
        now=datetime(2026,6,1,22,5,tzinfo=UTC);self.allow(now=now)
        data=series(now=now,missing=(datetime(2026,6,1,21,tzinfo=UTC),))
        self.assertTrue(series_health(data,data.symbol,Timeframe.H1,now)['valid'])
        now=datetime(2026,3,16,23,5,tzinfo=UTC);self.allow(now=now)
        self.assertIsNone(calendar.policy('XAU/USD',series(now=now),now))
    def test_brent_published_overnight_window(self):
        now=datetime(2026,12,1,1,5,tzinfo=UTC);self.allow('BRENT',now)
        data=series(now=datetime(2026,11,30,23,tzinfo=UTC),symbol='BRENT')
        self.assertTrue(series_health(data,data.symbol,Timeframe.H1,now)['valid'])
    def test_m5_price_freshness_and_active_gap_are_unchanged(self):
        self.allow();end=NOW.replace(second=0,microsecond=0)
        bars=[Candle(end-timedelta(minutes=5*(64-i)),100,102,99,101) for i in range(64)]
        bars.pop(-3)
        data=NS(symbol='XAU/USD',timeframe=Timeframe.M5,provider='ig',candles=bars)
        result=series_health(data,data.symbol,Timeframe.M5,NOW)
        self.assertFalse(result['valid']);self.assertNotIn('session_calendar',result)

    def test_unaligned_native_hour_keeps_its_existing_freshness_contract(self):
        now=datetime(2026,12,1,0,35,tzinfo=UTC);self.allow(now=now)
        data=series(now=now)
        data.candles=tuple(Candle(b.timestamp+timedelta(minutes=30),b.open,b.high,b.low,b.close) for b in data.candles)
        result=series_health(data,data.symbol,Timeframe.H1,now)
        self.assertTrue(result['valid']);self.assertNotIn('session_calendar',result)

if __name__=='__main__':unittest.main()
