import unittest
from datetime import UTC,datetime
from types import SimpleNamespace as NS
from unittest.mock import Mock
from market_analyst.paper_quotes import PaperQuoteCache

class BrokerSpecs(unittest.TestCase):
    def make(self,symbol):
        item=dict(instrument=dict(epic='PUBLIC.TEST',openingHours={'marketTimes':[{'openTime':'23:00','closeTime':'22:00'}]}),
            snapshot=dict(bid=100,offer=101,delayTime=0,marketStatus='TRADEABLE',updateTime=int(datetime.now(UTC).timestamp()*1000)))
        ig=NS(_markets={symbol:NS(ig_epic='PUBLIC.TEST')},_read_discovery=Mock(return_value=None),
              discover_market=Mock(return_value=None),_request=Mock(return_value={'marketDetails':[item]}))
        return ig,PaperQuoteCache(ig,(symbol,),monotonic=lambda:0)

    def test_full_specs_reuse_one_quote_request_and_do_not_authorize_calendar(self):
        ig,cache=self.make('XAU/USD');cache.refresh()
        self.assertEqual(ig._request.call_args.kwargs['params']['filter'],'ALL')
        self.assertEqual(ig._request.call_count,1)
        self.assertEqual(cache.quotes['XAU/USD']['bid'],100)
        self.assertFalse(ig._broker_session_specs['XAU/USD']['calendar_verified'])
        cache.refresh()
        self.assertEqual(ig._request.call_args.kwargs['params']['filter'],'SNAPSHOT_ONLY')
        self.assertEqual(ig._request.call_count,2)

    def test_forex_only_batches_retain_snapshot_filter(self):
        ig,cache=self.make('EUR/USD');cache.refresh()
        self.assertEqual(ig._request.call_args.kwargs['params']['filter'],'SNAPSHOT_ONLY')
        self.assertFalse(hasattr(ig,'_broker_session_specs'))

if __name__=='__main__':unittest.main()
