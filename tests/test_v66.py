import unittest
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch
import numpy as np
import pandas as pd
from market_analyst.v6_quant import clean,features,simulate,bootstrap,stats,panel
from market_analyst.v6_replay import replay,validate,rank,select
from market_analyst.v6_forward import run


def sample(n=1600):
    rng = np.random.default_rng(2)
    c = 100+rng.normal(0,.1,n).cumsum()
    o = np.r_[100,c[:-1]]
    return clean(pd.DataFrame(dict(open=o,high=np.maximum(o,c)+.03,low=np.minimum(o,c)-.03,
                                  close=c,spread=.01),index=pd.date_range("2020-01-01",periods=n,freq="5min",tz="UTC")))


class TestV66(unittest.TestCase):
    def test_prefix(self):
        d = sample()
        pd.testing.assert_frame_equal(features(d).iloc[:200],features(d.iloc[:200]))

    def test_bad(self):
        d = sample()
        for bad in (d.iloc[::-1],d.assign(spread=0),d.assign(high=0),d.assign(close=np.inf)):
            with self.assertRaises(ValueError):
                clean(bad)
        self.assertFalse(features(d.drop(d.index[-3])).valid.iloc[-1])

    def test_path(self):
        self.assertIsNone(simulate([(100,105,95,100,.01)],1,1,"fixed"))
        self.assertLess(simulate([(100,101,99,100,.1)],-1,1,"fixed"),0)
        self.assertLess(simulate([(100,101,99,100,.1),(95,96,94,95,.1)],1,1,"fixed"),-2)
        p = [(100,102,99,101,.01),(101,102,98,99,.01)]
        self.assertEqual(simulate(p,1,1,"breakeven"),0)
        self.assertEqual(simulate(p,1,1,"fixed"),-1)

    def test_missing_path_remains_in_universe(self):
        d = sample()
        i = next(i for i,x in enumerate(features(d).momentum) if i>96 and x)
        rows,bad = replay({"US30":d.drop(d.index[i+3])},.01,.01)
        self.assertGreater(bad.get("gap",0),0)
        self.assertTrue(rows.r.isna().any())

    def test_mc(self):
        self.assertEqual(stats([1,-2,4])["drawdown"],2)
        self.assertEqual(bootstrap([-1]*30,100)["loss_probability"],1)

    def test_folds(self):
        data = {"US30":sample()}
        rows,_ = replay(data,.01,.01)
        self.assertGreater(len(rows),0)
        self.assertEqual(len(rows)%6,0)
        result = validate(rows,data)
        self.assertEqual(len(result["walk"]),4)
        self.assertFalse(result["promotion"])

    def test_correlation_and_ranking(self):
        keys = ["US30","NAS100"]
        times = sample().index
        data = pd.DataFrame({k:np.arange(len(times)) for k in keys},index=times)
        train = pd.DataFrame([dict(symbol=k,rule="trend",regime="trend",policy="fixed",
                              side=1,stress=1.,at=times[120],end=times[145]) for k in keys for _ in range(40)])
        scores = rank(train)
        self.assertEqual(len(scores),2)
        picked,veto = select(train.iloc[[0,40]],scores,data)
        self.assertEqual(len(picked),1)
        self.assertEqual(veto["correlation_or_missing"],1)
        self.assertEqual(rank(train.iloc[:5]),{})

    def test_normalize(self):
        from tools.v66_normalize import normalize
        from io import StringIO
        src = "server;open;high;low;close;spread\\n2024.01.01 03:00;100;101;99;100;0.02\\n"
        data = normalize(StringIO(src.replace("\\n","\n")),"Europe/Istanbul")
        self.assertAlmostEqual(data.close.iloc[0],100.01)
        self.assertEqual(data.index[0].hour,0)

    def test_forward(self):
        d = sample()
        db = sqlite3.connect(":memory:")
        def feed(i):
            bars = [SimpleNamespace(timestamp=t,**r.to_dict()) for t,r in d.iloc[i-96:i].iterrows()]
            now = d.index[i].to_pydatetime()
            q = dict(bid=bars[-1].close,ask=bars[-1].close+.01,quote_at=now.isoformat())
            return {"US30":("test",bars,q,[])},now
        with patch("market_analyst.v51_reference.configured",return_value=None):
            i = next(i for i,x in enumerate(features(d).momentum) if i>96 and x)+1
            self.assertGreater(run(db,*feed(i))["new"],0)
            self.assertEqual(run(db,*feed(i))["new"],0)
            run(db,*feed(i+26))
            self.assertGreater(db.execute("SELECT count(*) FROM v66 WHERE state!='OPEN'").fetchone()[0],0)
        db.close()
