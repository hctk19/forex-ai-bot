"""The paper data adapter respects a shared request budget without invalidating sessions."""
from datetime import UTC,datetime
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch,Mock
from urllib.error import HTTPError
from io import BytesIO
import unittest,os
from market_analyst.ig_provider import IGMarketDataProvider,IGRateLimited

class ReadBudget(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED='true',V2_STATE_DIR=self.tmp.name))
        self.env.start();self.addCleanup(self.env.stop)
        self.p=IGMarketDataProvider(cache_path=Path(self.tmp.name)/'ig.db',transport=Mock())
        self.p.authenticate=Mock(return_value=True)
        self.p._authenticated=True
    def test_twenty_shared_requests_then_no_http_until_window_resets(self):
        with patch('market_analyst.ig_provider.time.monotonic',return_value=100):
            for i in range(20):self.p._check_read_budget()
            with self.assertRaises(IGRateLimited):self.p._check_read_budget()
        with patch('market_analyst.ig_provider.time.monotonic',return_value=161):self.p._check_read_budget()
        self.assertTrue(self.p._authenticated)
        self.p._transport.assert_not_called()
    def test_api_allowance_backoff_preserves_session_and_stops_repeat_http(self):
        error=HTTPError('https://public.test',403,'Forbidden',{'Retry-After':'120'},
            BytesIO(b'{"errorCode":"error.public-api.exceeded-api-key-allowance"}'))
        self.p._perform=Mock(side_effect=error)
        with patch('market_analyst.ig_provider.time.monotonic',return_value=100):
            with self.assertRaises(IGRateLimited):self.p._request('GET','/markets',version='1')
            with self.assertRaises(IGRateLimited):self.p._request('GET','/markets',version='1')
        self.p._perform.assert_called_once()
        self.p.authenticate.assert_called_once()
        self.assertTrue(self.p._authenticated)
        self.assertEqual(self.p._rest_retry_until,220)
        self.p._perform=Mock(return_value=(None,{'ok':True}))
        with patch('market_analyst.ig_provider.time.monotonic',return_value=221):
            self.assertEqual(self.p._request('GET','/markets',version='1'),{'ok':True})
    def test_historical_allowance_does_not_block_live_quote_budget(self):
        error=HTTPError('https://public.test',403,'Forbidden',{},
            BytesIO(b'{"errorCode":"error.public-api.exceeded-account-historical-data-allowance"}'))
        self.p._perform=Mock(side_effect=error)
        with self.assertRaises(IGRateLimited):self.p._request('GET','/prices/public',version='3')
        self.assertEqual(self.p._rest_retry_until,0)
        self.assertTrue(self.p._authenticated)
    def test_legacy_runtime_keeps_its_original_adapter_behavior(self):
        with patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED='false')):
            for i in range(25):self.p._check_read_budget()
        self.assertEqual(self.p._rest_call_times,[])

if __name__=='__main__':unittest.main()
