from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import unittest

from market_analyst.retest_study import compare, outcome


def bar(at, o, h, l, c):
    return SimpleNamespace(timestamp=at, open=o, high=h, low=l, close=c)


class RetestStudyTests(unittest.TestCase):
    def setUp(self):
        at = datetime(2026, 12, 1, 8, tzinfo=UTC)
        step = timedelta(minutes=5)
        self.rows = [bar(at-step, 99,100,98,99), bar(at,99,102,99,101)]
        self.rows += [bar(at+i*step, 101,103,100.5,102) for i in range(1,25)]
        self.inputs = dict(opened_at=(at+step).isoformat(),signal_at=at.isoformat(),
                           side=1,spread=0,stop=98,target=105)
        self.now = at+25*step

    def test_retest_enters_only_after_close(self):
        self.rows[2].low = 100
        self.rows[3].open = 102
        result = compare(self.inputs,self.rows,self.now)
        self.assertEqual(result["immediate"]["r"],1/3)
        self.assertEqual(result["retest"]["r"],0)

    def test_missed_trade_and_missing_history_are_distinct(self):
        self.assertEqual(compare(self.inputs,self.rows,self.now)["retest"]["status"],"NO_RETEST")
        self.assertEqual(compare(self.inputs,self.rows[:-1],self.now)["status"],"INCOMPLETE_HISTORY")
        self.assertIsNone(compare(self.inputs,self.rows,self.now-timedelta(seconds=1)))

    def test_sell_ambiguous_and_gap_stop(self):
        at = self.now
        self.assertEqual(outcome([bar(at,100,104,95,99)],-1,100,102,96,0)["status"],"AMBIGUOUS")
        self.assertEqual(outcome([bar(at,103,104,98,99)],-1,100,102,96,0)["r"],-1.5)
