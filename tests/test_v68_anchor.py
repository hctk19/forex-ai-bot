import unittest
from datetime import UTC,datetime,timedelta
from unittest.mock import Mock
from market_analyst.paper_quotes import PaperQuoteCache,anchor_candidates


def detail(epic,clock,status="TRADEABLE",delay=0):
    return dict(instrument=dict(epic=epic),snapshot=dict(updateTime=clock,marketStatus=status,delayTime=delay))


class TestAnchor(unittest.TestCase):
    names={"a":"GBP/CHF","b":"EUR/USD","c":"USD/JPY","d":"XAU/USD"}

    def test_overnight_and_delayed(self):
        now=datetime(2026,12,31,0,0,2,tzinfo=UTC)
        rows=[detail("a","23:59:12"),detail("b","23:59:59"),detail("c","00:00:02",delay=15),
              detail("d","00:00:02"),detail("b","00:00:02","CLOSED")]
        self.assertEqual(anchor_candidates(rows,self.names,now),[rows[1],rows[0],rows[2]])

    def test_one_request_and_stale_v4_rejected(self):
        now=datetime.now(UTC)-timedelta(seconds=1)
        rows=[detail("a",(now-timedelta(seconds=45)).strftime("%H:%M:%S")),
              detail("b",now.strftime("%H:%M:%S"))]
        for age in [0,60]:
            ig=Mock()
            ig._request.return_value={"snapshot":{"updateTimestampUTC":int((now.timestamp()-age)*1000)}}
            anchor=PaperQuoteCache(ig,[]).clock_anchor(rows,self.names)
            ig._request.assert_called_once_with("GET","/markets/b",version="4")
            self.assertEqual(anchor is None,age==60)
