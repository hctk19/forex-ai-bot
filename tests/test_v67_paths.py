import sqlite3
import unittest
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace
from market_analyst.v6_forward import run


class ShadowPath(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.now = datetime(2026,12,30,14,tzinfo=UTC)
        run(self.db,{},self.now)
        self.db.execute("INSERT INTO v66 VALUES(?,?,?,?,?,?,?,?,?,?,?,'OPEN',NULL)",
            ("TEST",1,int(self.now.timestamp())-7500,"ig","trend","range",1,1.,.01,"UNKNOWN","{}"))
        self.bars = [SimpleNamespace(timestamp=self.now-timedelta(minutes=5*i),
                     open=100.,high=100.1,low=99.9,close=100.) for i in range(70,0,-1)]

    def observe(self,bars,provider="ig",quote=None,delta=0):
        return run(self.db,{"TEST":(provider,bars,quote or {},[])},self.now+timedelta(seconds=delta))

    def test_no_quote_required_to_resolve(self):
        report=self.observe(self.bars)
        self.assertEqual(report["missing_quote"],1)
        self.assertEqual(report["usable"],0)
        self.assertEqual(report["MODEL_ONLY"],1)

    def test_source_and_gap(self):
        self.assertEqual(self.observe(self.bars,"other")["path_source_changed"],1)
        self.assertEqual(self.observe(self.bars[:-1])["pending_path"],1)
        self.assertEqual(self.observe(self.bars[:-1],delta=3600)["GAP"],1)

    def test_stale_and_future(self):
        for seconds,key in ((-121,"stale_quote"),(1,"future_quote")):
            q={"bid":100.,"ask":100.01,"quote_at":(self.now+timedelta(seconds=seconds)).isoformat()}
            self.assertEqual(self.observe(self.bars,quote=q)[key],1)
