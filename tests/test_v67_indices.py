import sqlite3
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from tools.import_paper_spec import convert
from market_analyst.v51_reference import configured


class IndexContracts(unittest.TestCase):
    def test_dynamic_only(self):
        row=dict(symbol="GER40",connected="1",accountCcy="USD",profitCcy="EUR",
                 mode="4",size="25",tick=".1",loss="2.8",profit="2.7",minimum=".01",
                 step=".01",bid="20000",ask="20001")
        self.assertFalse(convert([row],["GER40"])[0])
        for bad in (dict(mode="0"),dict(profitCcy="GBP"),dict(size="nan"),dict(loss="0")):
            self.assertFalse(convert([{**row,**bad}],["GER40"],dynamic_indices=True)[0])
        specs,reject=convert([row],["GER40"],dynamic_indices=True)
        self.assertFalse(reject)
        self.assertNotIn("usd_loss_per_tick_one_lot",specs["GER40"])
        db=sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE v6_fx_quotes(symbol,at,bid,ask)")
        db.execute("INSERT INTO v6_fx_quotes VALUES('EUR/USD','2026-12-30T15:00:00+00:00',1.05,1.06)")
        trade=SimpleNamespace(symbol="GER40",entry=20000.,stop=19990.,target=20020.,
                              estimated_slippage=0.,equity=1000.,side="BUY")
        with patch.dict("os.environ",{"PAPER_V51_MT5_CONTRACTS":json.dumps(specs)}):
            self.assertIsNone(configured(db,trade,"2026-12-30T15:00:31+00:00"))
            self.assertIsNone(configured(db,trade,"2026-12-30T14:59:59+00:00"))
            result=configured(db,trade,"2026-12-30T15:00:15+00:00")
            self.assertAlmostEqual(result["stop_usd"],2.65)
            self.assertAlmostEqual(result["target_usd"],5.25)
