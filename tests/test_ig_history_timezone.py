"""Account-clock serialization is separate from immutable broker UTC timestamps."""
from contextlib import closing
from datetime import UTC,datetime,timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch
from urllib.parse import urlsplit,parse_qs
import os,tempfile,unittest
from market_analyst.ig_provider import IGMarketDataProvider,IGMarket,_parse_prices
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.models import Timeframe
NOW=datetime(2026,11,24,19,31,tzinfo=UTC)
def bar(local,utc=None):
    r=dict(snapshotTime=local,openPrice=dict(bid=100,ask=102),
        highPrice=dict(bid=102,ask=104),lowPrice=dict(bid=99,ask=101),
        closePrice=dict(bid=101,ask=103))
    if utc is not None:r["snapshotTimeUTC"]=utc
    return r
class Timezones(unittest.TestCase):
    def provider(self):
        tmp=tempfile.TemporaryDirectory();self.addCleanup(tmp.cleanup)
        with patch.dict(os.environ,{"IG_API_KEY":"offline","IG_IDENTIFIER":"offline","IG_PASSWORD":"offline"}):
            p=IGMarketDataProvider(cache_path=Path(tmp.name)/"ig.db",transport=Mock())
        p.candle_store=CommodityCandleStore(database_url="",sqlite_path=Path(tmp.name)/"candles.db")
        p.discover_market=Mock(return_value=IGMarket("XAU/USD","Gold","GOLD","XAUUSD"))
        p.cached_candles=Mock(return_value=None)
        p._historical_network_permitted=Mock(return_value=True)
        p._bootstrap_network_permitted=Mock(return_value=True)
        return p
    def test_local_eight_hour_offset_crosses_date_without_relabeling_prices(self):
        result=_parse_prices([bar("2026/11/25 03:25:00")],300,NOW,local_offset_minutes=480)
        self.assertEqual(result[0].timestamp,datetime(2026,11,24,19,25,tzinfo=UTC))
        self.assertEqual(result[0].close,102)
    def test_local_forming_bar_is_still_rejected_after_conversion(self):
        self.assertEqual(_parse_prices([bar("2026/11/25 03:30:00")],300,NOW,local_offset_minutes=480),())
    def test_explicit_utc_field_wins_over_local_clock_and_account_offset(self):
        result=_parse_prices([bar("2026/11/25 03:25:00","2026-11-24T19:25:00Z")],300,NOW,local_offset_minutes=-300)
        self.assertEqual(result[0].timestamp,datetime(2026,11,24,19,25,tzinfo=UTC))
    def test_negative_offset_and_explicit_zone_are_handled_once(self):
        for local,offset in (("2026/11/24 14:25:00",-300),("2026-11-25T03:25:00+08:00",480)):
            with self.subTest(local=local):
                result=_parse_prices([bar(local)],300,NOW,local_offset_minutes=offset)
                self.assertEqual(result[0].timestamp,datetime(2026,11,24,19,25,tzinfo=UTC))
    def test_unknown_account_timezone_does_not_guess_local_timestamp(self):
        self.assertEqual(_parse_prices([bar("2026/11/25 03:25:00")],300,NOW,local_offset_minutes=None),())
    def test_session_offset_is_verified_metadata_not_a_hardcoded_country(self):
        for offset,expected in ((8,480),(0,0),(-5,-300),(5.5,330),(True,None),(15,None),("bad",None)):
            with self.subTest(offset=offset):
                p=self.provider()
                p._perform=Mock(return_value=(NS(status=200,headers={"CST":"offline-cst","X-SECURITY-TOKEN":"offline-token"}),
                    dict(timezoneOffset=offset,currentAccountId="offline",accounts=[],lightstreamerEndpoint="offline")))
                self.assertTrue(p.authenticate())
                self.assertEqual(p._history_offset_minutes,expected)
    def test_utc_gap_is_serialized_in_account_clock_and_returned_utc_stays_unchanged(self):
        p=self.provider();p._history_offset_minutes=480
        p._request=Mock(return_value=dict(prices=[bar("2026/11/25 03:25:00","2026-11-24T19:25:00Z")]))
        with patch("market_analyst.ig_provider.datetime",Mock(wraps=datetime,now=Mock(return_value=NOW))):
            candles=p.repair_intraday_gap("XAU/USD",32)
        params=parse_qs(urlsplit(p._request.call_args.args[1]).query)
        self.assertEqual(params["to"],["2026-11-25T03:31:00"])
        self.assertEqual(candles[-1].timestamp,datetime(2026,11,24,19,25,tzinfo=UTC))
    def test_full_v2_read_accepts_verified_local_clock_and_drops_live_bar(self):
        p=self.provider();p._history_offset_minutes=480
        p._request=Mock(return_value=dict(prices=[bar("2026/11/25 03:25:00"),bar("2026/11/25 03:30:00")]))
        with patch("market_analyst.ig_provider.datetime",Mock(wraps=datetime,now=Mock(return_value=NOW))):
            candles=p.get_completed_candles("XAU/USD",Timeframe.M5,1)
        self.assertEqual(candles[-1].timestamp,datetime(2026,11,24,19,25,tzinfo=UTC))
        self.assertEqual(p._request.call_count,1)

if __name__=="__main__":unittest.main()
