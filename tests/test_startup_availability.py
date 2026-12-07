import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock
from market_analyst.scan_availability import record
from market_analyst.analysis_split import QuotaAnalysisSplit


class CoverageTests(unittest.TestCase):
    def test_closed_and_unknown_excluded_and_restarts_preserved(self):
        now = datetime(2026,12,2,9,tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"availability.db"
            for i, sample in enumerate(("CLOSED","MISSED","MISSED","UNKNOWN","READY")):
                result = record(path,[("XAU/USD",sample)],now+timedelta(minutes=5*i))
            self.assertEqual(result["XAU/USD"],dict(open_scans=3,missed=2,unknown=1,broker_closed=1,recoveries=0,last_recovery_seconds=None,longest_observed_gap_seconds=300))
            self.assertEqual(record(path,[("XAU/USD","READY")],now+timedelta(days=2))["XAU/USD"]["open_scans"],1)

    def test_only_recent_open_gaps_use_startup_budget(self):
        now = datetime(2026,12,2,9,1,tzinfo=UTC)
        repair = Mock(return_value=())
        store = NS(latest=lambda s,tf:NS(timestamp=now.replace(minute=50)-timedelta(hours=1)))
        ig = NS(candle_store=store,repair_intraday_gap=repair)
        obj = NS(parent=NS(ig=ig),uses_ig=lambda s:True,clock=lambda:now)
        quotes = {s:dict(market_status="TRADEABLE",received_at=now.isoformat()) for s in ("A","B","C","D")}
        quotes["A"]["market_status"]="CLOSED"
        for _ in range(2):
            QuotaAnalysisSplit.recover_startup_m5(obj,quotes,quotes)
        self.assertEqual([c.args[0] for c in repair.call_args_list],["B","C"])
