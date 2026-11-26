"""Regression coverage for 48-asset candidate visibility and expired index models."""
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from market_analyst.assets import PROFILES
from market_analyst.evidence_reports import candidate_report
from market_analyst.family_strategies import opening_range, opening_range_window
from market_analyst.instrument_profiles import get_profile
from market_analyst.instrument_strategies import _pattern, propose
from market_analyst.models import Timeframe
from market_analyst.telegram_status import status_text
from market_analyst.agents.runtime import PaperJournal
from test_instrument_v1 import plan_data, NOW


def scan(at, assets):
    return dict(at=at.isoformat(), payload=json.dumps(dict(assets=assets)))


def waiting(**extra):
    return dict(decision="WAIT", final_decision="WAIT", data_state="CURRENT_DATA",
        blockers=["INSTRUMENT_SETUPS_NOT_CONFIRMED"],
        strategy_evidence=dict(closest_model="trend_pullback", closest_side="BUY",
            checks={"candle_body": False, "h1_direction": True}), **extra)


class CandidateVisibility(unittest.TestCase):
    def test_all_48_waits_include_forex_and_nearest_direction_without_approval(self):
        rows=[scan(NOW,{s:waiting() for s in PROFILES})]
        text="\n".join(candidate_report(rows))
        for symbol in PROFILES:
            self.assertIn(symbol+" | WAIT |",text)
        self.assertIn("trend_pullback BUY",text)
        self.assertIn("candle_body",text)
        self.assertIn("WAIT modeli/yoni islem onayi degildir",text)
        self.assertNotIn("PAPER ACILDI",text)

    def test_old_direction_never_replaces_latest_wait(self):
        rows=[scan(NOW,{"EUR/USD":waiting()}),
              scan(NOW-timedelta(days=2),{"EUR/USD":dict(decision="SELL")})]
        text="\n".join(candidate_report(rows))
        self.assertIn("EUR/USD | WAIT |",text)
        self.assertIn("Onceki yon UTC",text)
        self.assertIn("SELL (guncel giris degil)",text)
        self.assertNotIn("EUR/USD | SELL |",text)

    def test_missing_latest_asset_cannot_be_backfilled_from_history(self):
        rows=[scan(NOW,{}),scan(NOW-timedelta(minutes=5),
                               {"XAU/USD":dict(decision="BUY")})]
        text="\n".join(candidate_report(rows))
        self.assertIn("XAU/USD | SON TARAMADA KAYIT YOK",text)
        self.assertNotIn("XAU/USD | BUY",text)

    def test_verbose_48_asset_report_survives_telegram_length_budget(self):
        assets={}
        for symbol in PROFILES:
            row=waiting()
            row["strategy_evidence"]["checks"]={f"failed_condition_{i}":False for i in range(30)}
            assets[symbol]=row
        rows=[scan(NOW,assets),scan(NOW-timedelta(days=1),
            {s:dict(decision="BUY") for s in PROFILES})]
        text="\n".join(candidate_report(rows))
        self.assertLess(len(text),13500)
        for symbol in PROFILES:self.assertIn(symbol+" | WAIT |",text)

    def test_post_strategy_veto_and_rr_are_preserved(self):
        row=waiting()
        row["blockers"]=["GROUP_SPREAD_THRESHOLD"]
        row["strategy_evidence"]["checks"]={"net_rr":False}
        row["strategy_evidence"]["attempts"]=[dict(model="trend_pullback",side="BUY",
                                                  net_rr=1.2,minimum_rr=1.6)]
        text="\n".join(candidate_report([scan(NOW,{"EUR/USD":row})]))
        self.assertIn("GROUP_SPREAD_THRESHOLD",text)
        self.assertIn("Net RR=1.20 | gereken=1.6",text)

    def test_status_command_reads_latest_stale_scan_and_72_hour_history_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"main.db"
            PaperJournal(path,team_lab=False)
            with closing(sqlite3.connect(path)) as db:
                for item in [scan(NOW-timedelta(days=4),{"EUR/USD":waiting()})]:
                    db.execute("INSERT INTO v3_market_group_scans(at,payload) VALUES(?,?)",
                               (item["at"],item["payload"]))
                db.commit()
            before=path.read_bytes()
            text=status_text(path,"/adaylar",now=NOW)
            self.assertIn("GUNCELLIGI DOGRULANMADI",text)
            self.assertIn("EUR/USD | WAIT |",text)
            self.assertEqual(before,path.read_bytes())

    def test_72_hour_history_is_included_in_status_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"main.db";PaperJournal(path,team_lab=False)
            with closing(sqlite3.connect(path)) as db:
                for item in [scan(NOW-timedelta(hours=48),{"EUR/USD":dict(decision="SELL")}),
                             scan(NOW,{"EUR/USD":waiting()})]:
                    db.execute("INSERT INTO v3_market_group_scans(at,payload) VALUES(?,?)",
                               (item["at"],item["payload"]))
                db.commit()
            text=status_text(path,"/adaylar",now=NOW)
            self.assertIn("SELL (guncel giris degil)",text)

    def test_empty_history_explicitly_unverified(self):
        text="\n".join(candidate_report([]))
        self.assertIn("dogrulanamiyor",text)


class IndexModelDiagnostics(unittest.TestCase):
    def test_expired_window_is_not_missing_candles(self):
        data=plan_data(symbol="GER40")
        history={tf:list(series.candles) for tf,series in data.series.items()}
        result=_pattern("opening_range",get_profile("GER40"),history,1,.6,NOW)
        self.assertEqual(result["model_status"],"ENTRY_WINDOW_ENDED")
        self.assertFalse(result["model_available"])
        self.assertNotIn("opening_range_data",result["checks"])
        self.assertFalse(result["checks"]["opening_range_window"])

    def test_missing_candles_during_valid_window_remain_data_failure(self):
        now=datetime(2026,11,24,9,30,tzinfo=UTC)
        data=plan_data(symbol="GER40")
        history={tf:list(series.candles) for tf,series in data.series.items()}
        result=_pattern("opening_range",get_profile("GER40"),history,1,.6,now)
        self.assertEqual(result["model_status"],"OPENING_RANGE_CANDLES_MISSING")
        self.assertTrue(result["model_available"])
        self.assertFalse(result["checks"]["opening_range_data"])

    def test_expired_opening_model_cannot_hide_other_model_failures(self):
        from market_analyst.instrument_strategies import _pattern as original
        def pattern(name,*args):
            if name=="opening_range":return original(name,*args)
            return dict(model=name,side="BUY" if args[2]==1 else "SELL",
                        checks=dict(h1_direction=False,mtf_alignment=False,candle_body=False))
        with patch("market_analyst.instrument_strategies._pattern",side_effect=pattern):
            result=propose(plan_data(symbol="GER40"),now=NOW)
        self.assertFalse(result["accepted"])
        self.assertNotEqual(result["evidence"]["closest_model"],"opening_range")
        self.assertIn("mtf_alignment",result["evidence"]["checks"])

    def test_rr_rejection_keeps_the_confirmed_setup_visible(self):
        data=plan_data();series=dict(data.series)
        bars=list(series[Timeframe.M15].candles)
        bars[30]=replace(bars[30],high=100.9)
        series[Timeframe.M15]=replace(series[Timeframe.M15],candles=bars)
        result=propose(replace(data,series=series),now=NOW)
        self.assertFalse(result["accepted"])
        self.assertEqual(result["evidence"]["closest_model"],"trend_pullback")
        self.assertEqual(result["evidence"]["closest_side"],"BUY")
        self.assertEqual(result["evidence"]["failed_checks"],["net_rr"])

    def test_dst_and_window_boundaries_keep_existing_entry_window(self):
        for opening in [datetime(2026,7,10,13,30,tzinfo=UTC),
                        datetime(2026,11,24,14,30,tzinfo=UTC)]:
            self.assertFalse(opening_range_window("NAS100",opening+timedelta(minutes=29))["active"])
            self.assertTrue(opening_range_window("NAS100",opening+timedelta(minutes=30))["active"])
            self.assertTrue(opening_range_window("NAS100",opening+timedelta(seconds=12600))["active"])
            self.assertFalse(opening_range_window("NAS100",opening+timedelta(seconds=12601))["active"])


if __name__=="__main__":unittest.main()
