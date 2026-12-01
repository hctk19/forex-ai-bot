import importlib.util
import unittest
from datetime import UTC,datetime,timedelta
from tempfile import TemporaryDirectory
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from market_analyst.models import Candle,Timeframe
from market_analyst.assets import PROFILES
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.yahoo_minute_repair import exact_m5,coherent_join,repair_cached_sources
from market_analyst.market_groups import group_for

NOW=datetime(2026,12,1,3,0,10,tzinfo=UTC)
END=NOW.replace(second=0,microsecond=0)

def rows(seconds,count,end):
    return tuple(Candle(end-timedelta(seconds=seconds*(count-i)),1.1,1.1003,1.0998,1.1001) for i in range(count))

class FakeYahoo:
    def __init__(self):
        self.data={tf:rows(s,400,END-timedelta(hours=4)) for tf,s in ((Timeframe.M5,300),(Timeframe.M15,900),(Timeframe.H1,3600))}
        self.minutes=rows(60,2100,END);self.requests=[];self.writes=[];self.guard=None
    def cached_candles(self,symbol,tf,limit,**kwargs):return self.data[tf]
    def yahoo_symbol(self,symbol):return symbol
    def _download_batch(self,tickers,interval,period):
        if self.guard:self.guard(len(tickers))
        self.requests.append((tickers,interval,period))
        return {s:self.minutes for s in tickers}
    def _normalize_frame(self,symbol,tf,frame,*,required_rows,source_seconds):
        assert source_seconds==60
        return frame[-required_rows:]
    def _write_cache(self,symbol,tf,limit,bars):
        self.writes.append((symbol,tf,limit,bars));self.data[tf]=bars

def run(yf,symbols=('EUR/GBP',),ig=None):
    with patch('market_analyst.yahoo_minute_repair.select_ticker',side_effect=lambda f,s,n:f[s]):
        repair_cached_sources(yf,symbols,now=NOW,ig=ig)

class MinuteRepair(unittest.TestCase):
    def test_exact_buckets_preserve_real_ohlc_and_skip_incomplete(self):
        data=list(rows(60,11,END+timedelta(minutes=1)))
        result=exact_m5(data,NOW)
        self.assertEqual(len(result),2)
        self.assertEqual(result[-1].timestamp,END-timedelta(minutes=5))
        self.assertEqual((result[-1].open,result[-1].high,result[-1].low,result[-1].close),(1.1,1.1003,1.0998,1.1001))
        missing=[b for b in data if b.timestamp!=END-timedelta(minutes=3)]
        self.assertEqual(len(exact_m5(missing,NOW)),1)

    def test_current_minute_source_repairs_all_three_cached_timeframes(self):
        yf=FakeYahoo();run(yf)
        self.assertEqual(yf.requests,[(('EUR/GBP',),'1m','5d')])
        self.assertEqual({w[1] for w in yf.writes},{Timeframe.M5,Timeframe.M15,Timeframe.H1})
        self.assertTrue(all(len(w[3])==400 for w in yf.writes))
        self.assertEqual(yf.data[Timeframe.M5][-1].timestamp,END-timedelta(minutes=5))

    def test_stale_minute_source_never_relabels_old_data_as_current(self):
        yf=FakeYahoo();yf.minutes=rows(60,2100,END-timedelta(hours=1));run(yf)
        self.assertEqual(yf.writes,[])

    def test_gap_in_recent_minutes_never_becomes_a_fabricated_bar(self):
        yf=FakeYahoo();yf.minutes=tuple(b for b in yf.minutes if b.timestamp!=END-timedelta(minutes=3));run(yf)
        self.assertEqual(yf.writes,[])

    def test_price_family_mismatch_is_blocked(self):
        yf=FakeYahoo();yf.minutes=tuple(Candle(b.timestamp,11,11.03,10.98,11.001) for b in yf.minutes);run(yf)
        self.assertEqual(yf.writes,[])

    def test_stalled_commodity_cache_uses_same_yahoo_ticker_only(self):
        yf = FakeYahoo()
        run(yf, ('BRENT',))
        self.assertEqual(yf.requests, [(('BRENT',), '1m', '5d')])
        self.assertEqual(yf.data[Timeframe.M5][-1].timestamp, END-timedelta(minutes=5))

    def test_current_native_data_requires_no_extra_download(self):
        yf=FakeYahoo();yf.data[Timeframe.M5]=rows(300,400,END);run(yf)
        self.assertEqual(yf.requests,[])

    def test_existing_download_reservation_can_stop_the_alternative(self):
        yf=FakeYahoo()
        def deny(units):raise RuntimeError('YF_LOCAL_DOWNLOAD_BUDGET_EXHAUSTED')
        yf.guard=deny;run(yf)
        self.assertEqual(yf.requests,[]);self.assertEqual(yf.writes,[])

    def test_current_canonical_ig_tail_is_reused_before_extra_yahoo_requests(self):
        yf=FakeYahoo()
        with TemporaryDirectory() as tmp:
            store=CommodityCandleStore(database_url='',sqlite_path=Path(tmp)/'c.db')
            store.upsert('EUR/GBP',Timeframe.M5,rows(300,6,END),source='IG_STREAM')
            run(yf,ig=NS(candle_store=store))
        self.assertEqual(yf.requests,[])

    def test_at_most_24_symbols_are_attempted_per_scan(self):
        yf=FakeYahoo();symbols=[s for s in PROFILES if group_for(s)=='forex']
        run(yf,symbols)
        self.assertLessEqual(sum(len(r[0]) for r in yf.requests),24)
        self.assertTrue(all(len(r[0])<=6 for r in yf.requests))

    @unittest.skipUnless(importlib.util.find_spec('pandas'),'pandas is installed in full CI')
    def test_real_normalizer_uses_one_minute_completion_for_source_rows(self):
        import pandas as pd
        from market_analyst.yfinance_provider import YFinanceProvider
        with TemporaryDirectory() as tmp:
            yf=YFinanceProvider(cache_path=Path(tmp)/'y.db')
            stamps=pd.date_range(END-timedelta(minutes=10),periods=11,freq='min')
            frame=pd.DataFrame({'Open':1.1,'High':1.1003,'Low':1.0998,'Close':1.1001,'Volume':0},index=stamps)
            class ClockMeta(type):
                def __instancecheck__(cls,value):return isinstance(value,datetime)
            class Clock(datetime,metaclass=ClockMeta):
                @classmethod
                def now(cls,tz=None):return NOW
            with patch('market_analyst.yfinance_provider.datetime',Clock):
                normalized=yf._normalize_frame('EUR/GBP',Timeframe.M5,frame,required_rows=20,source_seconds=60)
            self.assertEqual(normalized[-1].timestamp,END-timedelta(minutes=1))
            self.assertEqual(len(normalized),10)

if __name__=='__main__':unittest.main()
