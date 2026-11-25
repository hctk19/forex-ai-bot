"""Hourly repair uses verified account-clock bounds and actual completed UTC bars."""
from datetime import UTC,datetime
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import Mock,patch
from urllib.parse import urlparse,parse_qs
import unittest,os
from market_analyst.ig_provider import IGMarketDataProvider,IGMarket

NOW=datetime(2026,11,25,10,12,tzinfo=UTC)
class Clock(datetime):
    @classmethod
    def now(cls,tz=None):return NOW if tz else NOW.replace(tzinfo=None)

class HourlyTail(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,dict(V2_STATE_DIR=self.tmp.name,DATABASE_URL=''))
        self.env.start();self.addCleanup(self.env.stop)
        self.p=IGMarketDataProvider(cache_path=Path(self.tmp.name)/'ig.db',transport=Mock())
        self.p._history_offset_minutes=480
        self.p.discover_market=Mock(return_value=IGMarket('EUR/USD','EUR/USD','PUBLIC.EPIC','EURUSD'))
        self.p._historical_network_permitted=Mock(return_value=True)
        self.p._bootstrap_network_permitted=Mock(return_value=True)
        self.row=dict(snapshotTimeUTC='2026-11-25T09:00:00',snapshotTime='2026/11/25 17:00:00',
            openPrice=dict(bid=1.149,ask=1.151),highPrice=dict(bid=1.151,ask=1.153),
            lowPrice=dict(bid=1.147,ask=1.149),closePrice=dict(bid=1.149,ask=1.151))
    def read(self):
        with patch('market_analyst.ig_provider.datetime',Clock):
            return self.p.repair_hourly_tail('EUR/USD')
    def test_completed_utc_bar_and_account_local_request_bounds(self):
        self.p._request=Mock(return_value=dict(prices=[self.row]))
        got=self.read()
        self.assertEqual(got[-1].timestamp,datetime(2026,11,25,9,0,tzinfo=UTC))
        params=parse_qs(urlparse(self.p._request.call_args.args[1]).query)
        self.assertEqual(params['resolution'],['HOUR'])
        self.assertEqual(params['from'],['2026-11-25T12:00:00'])
    def test_local_only_or_forming_rows_cannot_become_completed_hourly_evidence(self):
        local=dict(self.row);local.pop('snapshotTimeUTC')
        forming=dict(self.row,snapshotTimeUTC='2026-11-25T10:00:00')
        self.p._request=Mock(return_value=dict(prices=[local,forming]))
        self.assertEqual(self.read(),())
    def test_one_bounded_hourly_request_per_m5_boundary(self):
        self.p._request=Mock(return_value=dict(prices=[self.row]))
        self.read();self.read()
        self.p._request.assert_called_once()

if __name__=='__main__':unittest.main()
