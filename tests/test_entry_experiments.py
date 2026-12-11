"""Forward entry experiments: isolation, four hypotheses, costs, tracking and coverage."""
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch, Mock

from market_analyst.assets import PROFILES
from market_analyst.models import Timeframe,Candle
from market_analyst.entry_policies import POLICIES,apply_pattern,experiment_evidence
from market_analyst.entry_lab import EntryLab,ExperimentJournal,read_report,report_lines,lane_path
from market_analyst.instrument_strategies import propose
from market_analyst.family_strategies import trend
from market_analyst.agents.family_gate import finalize_snapshot
from market_analyst.agents.runtime import PaperJournal
from market_analyst.telegram_status import status_text,authorized_command
from test_instrument_v1 import plan_data,reversal_data,snapshot,NOW,clear,calendar

def change(data,tf,updates):
    series=dict(data.series);bars=list(series[tf].candles)
    for index,values in updates.items():bars[index]=replace(bars[index],**values)
    series[tf]=replace(series[tf],candles=bars)
    return replace(data,series=series)

def wick_data():
    return change(reversal_data(),Timeframe.M5,{-1:dict(open=100.5,close=100.55,low=99.95,high=100.6)})

def trigger_data():
    return change(reversal_data(),Timeframe.M5,{-1:dict(open=100.1,close=100.25,low=100.02,high=100.28)})

def provider(data,*,delay="REALTIME",age=0,spread=.01,market=True):
    close=data.get(Timeframe.M5).candles[-1].close
    def quote(symbol,*,now):
        return dict(bid=close-spread/2,ask=close+spread/2,
            timestamp=now-timedelta(seconds=age),provider="offline_quote",
            delay_status=delay,new_entry_allowed=market)
    stream=NS(paper_quote=Mock(side_effect=quote))
    ig=NS(stream=stream,execution_quality=Mock(side_effect=AssertionError("No experiment HTTP")))
    return NS(ig=ig)

def run_lab(lab,data,*,now=NOW,p=None,news=None,batch=None):
    with patch.dict(os.environ,{"V3_REFERENCE_DEMO_ENABLED":"true"}):
        lab.evaluate(data,now=now,provider=p or provider(data),
                     calendar_batch=batch if batch is not None else calendar(now),
                     news_sources_verified=True,news_context=news if news is not None else clear(data.symbol,now))


class EntryHypotheses(unittest.TestCase):
    def test_two_close_pullback_requires_all_other_checks(self):
        for side in (1, -1):
            bars = [NS(open=100 + side*i, close=100 + side*(i+.8),
                       low=min(100 + side*i, 100 + side*(i+1)),
                       high=max(100 + side*i, 100 + side*(i+1))) for i in range(2)]
            history = {Timeframe.M5: bars, Timeframe.M15: [], Timeframe.H1: []}
            for trigger in (True, False):
                pattern = {"checks": {"candle_body": False, "trigger_structure": trigger}}
                result = apply_pattern(pattern, "trend_pullback", None, history, side, 1,
                                       "pullback_followthrough")
                self.assertEqual(result["checks"]["candle_body"], trigger)

    def test_wick_reversal_changes_only_experiment_and_preserves_reclaim(self):
        data=wick_data()
        baseline=propose(data,now=NOW)
        self.assertFalse(baseline["accepted"])
        self.assertEqual(baseline["evidence"]["failed_checks"],["candle_body"])
        changed=propose(data,now=NOW,entry_policy="candle_confirmation")
        self.assertTrue(changed["accepted"],changed)
        self.assertTrue(changed["evidence"]["checks"]["two_closed_reclaims"])
        self.assertIn("entrylab_v1_candle_confirmation",changed["strategy_id"])
        self.assertEqual(propose(data,now=NOW),baseline)

    def test_wick_cannot_replace_missing_two_reclaims(self):
        data=change(wick_data(),Timeframe.M5,{-2:dict(close=99.99,low=99.9)})
        self.assertFalse(propose(data,now=NOW,entry_policy="candle_confirmation")["accepted"])

    def test_early_trigger_accepts_confirmed_recovery_before_previous_high_break(self):
        data=trigger_data()
        self.assertFalse(propose(data,now=NOW)["accepted"])
        result=propose(data,now=NOW,entry_policy="early_trigger")
        self.assertTrue(result["accepted"],result)
        bars=data.get(Timeframe.M5).candles
        self.assertLess(bars[-1].close,bars[-2].high)
        self.assertTrue(result["evidence"]["checks"]["liquidity_sweep"])
        self.assertTrue(result["evidence"]["entry_policy_evidence"]["early_close_confirmation"])

    def test_early_trigger_does_not_ignore_failed_sweep(self):
        data=change(trigger_data(),Timeframe.M5,{-3:dict(low=100.05)})
        result=propose(data,now=NOW,entry_policy="early_trigger")
        self.assertFalse(result["accepted"],result)

    def neutral_history(self):
        data=plan_data()
        history={tf:list(series.candles) for tf,series in data.series.items()}
        closes=[100-i*.01 for i in range(75)]+[99.26,99.28,99.30,99.32,99.34]
        history[Timeframe.M15]=[replace(b,open=c-.01,close=c,low=c-.1,high=c+.1)
                                   for b,c in zip(history[Timeframe.M15],closes)]
        return history

    def test_neutral_m15_requires_actual_recovery_and_aligned_h1(self):
        from market_analyst.instrument_profiles import get_profile
        history=self.neutral_history()
        self.assertEqual(trend(history[Timeframe.M15]),0)
        original=dict(model="break_retest",side="BUY",checks=dict(mtf_alignment=False,h1_direction=True))
        result=apply_pattern(original,"break_retest",get_profile("EUR/USD"),history,1,.6,"neutral_m15")
        self.assertTrue(result["checks"]["mtf_alignment"])
        self.assertTrue(result["entry_policy_evidence"]["neutral_m15_recovery"])
        # A real downtrend on M15 cannot be re-labelled neutral.
        history[Timeframe.M15]=[replace(b,close=101-i*.01,open=101.01-i*.01,
                                        high=101.2-i*.01,low=100.8-i*.01)
                                for i,b in enumerate(history[Timeframe.M15])]
        original=dict(model="break_retest",side="BUY",checks=dict(mtf_alignment=False,h1_direction=True))
        self.assertFalse(apply_pattern(original,"break_retest",get_profile("EUR/USD"),
                                      history,1,.6,"neutral_m15")["checks"]["mtf_alignment"])

    def test_neutral_m15_does_not_override_opposing_h1(self):
        from market_analyst.instrument_profiles import get_profile
        history=self.neutral_history()
        history[Timeframe.H1]=[replace(b,close=101-i*.01,open=101.01-i*.01,
                                      high=101.2-i*.01,low=100.8-i*.01)
                              for i,b in enumerate(history[Timeframe.H1])]
        original=dict(model="break_retest",side="BUY",checks=dict(mtf_alignment=False,h1_direction=False))
        result=apply_pattern(original,"break_retest",get_profile("EUR/USD"),history,1,.6,"neutral_m15")
        self.assertFalse(result["checks"]["mtf_alignment"])
        self.assertFalse(result["checks"]["h1_direction"])

    def test_structural_stop_uses_confirmed_pivot_and_keeps_target_and_atr_floor(self):
        from market_analyst.instrument_profiles import get_profile
        data=change(plan_data(),Timeframe.M5,{-5:dict(low=99.0)})
        old=propose(data,now=NOW)
        new=propose(data,now=NOW,entry_policy="structural_stop")
        self.assertTrue(old["accepted"] and new["accepted"],(old,new))
        self.assertGreater(new["stop"],old["stop"])
        self.assertEqual(new["target"],old["target"])
        self.assertGreaterEqual((new["entry"]-new["stop"])/new["atr"],get_profile("EUR/USD").stop_floor)
        self.assertEqual(new["evidence"]["stop_policy_evidence"]["source"],"LATEST_CONFIRMED_PULLBACK_PIVOT")

    def test_neutral_m15_is_a_complete_new_plan_with_buy_sell_symmetry(self):
        data=plan_data();series=dict(data.series)
        closes=[100-i*.01 for i in range(75)]+[99.26,99.28,99.30,99.32,99.34]
        series[Timeframe.M15]=replace(series[Timeframe.M15],candles=[
            replace(b,open=c-.01,close=c,low=c-.1,high=c+.1)
            for b,c in zip(series[Timeframe.M15].candles,closes)])
        data=replace(data,series=series)
        data=change(data,Timeframe.M5,{
            -4:dict(open=100.65,close=100.9,high=101,low=100.5),
            -3:dict(open=100.7,close=100.8,high=100.95,low=100.55),
            -2:dict(open=100.8,close=100.9,high=101,low=100.7),
            -1:dict(open=100.9,close=101.2,high=101.3,low=100.8)})
        for side in ("BUY","SELL"):
            trial=data
            if side=="SELL":
                trial=replace(data,series={tf:replace(series,candles=[
                    replace(b,open=200-b.open,close=200-b.close,high=200-b.low,low=200-b.high)
                    for b in series.candles]) for tf,series in data.series.items()})
            baseline=propose(trial,now=NOW)
            changed=propose(trial,now=NOW,entry_policy="neutral_m15")
            self.assertFalse(baseline["accepted"],baseline)
            self.assertTrue(changed["accepted"],changed)
            self.assertEqual(changed["reason"],"break_retest")
            self.assertEqual(changed["side"],side)
            self.assertEqual(changed["evidence"]["m15_trend"],0)

    def test_wick_and_early_trigger_are_symmetric_for_short_entries(self):
        for policy,fixture in (("candle_confirmation",wick_data),("early_trigger",trigger_data)):
            data=fixture()
            data=replace(data,series={tf:replace(series,candles=[
                replace(b,open=200-b.open,close=200-b.close,high=200-b.low,low=200-b.high)
                for b in series.candles]) for tf,series in data.series.items()})
            self.assertFalse(propose(data,now=NOW)["accepted"],policy)
            result=propose(data,now=NOW,entry_policy=policy)
            self.assertTrue(result["accepted"],result)
            self.assertEqual(result["side"],"SELL")

    def test_all_policies_reject_stale_data_and_keep_minimum_rr(self):
        for policy in POLICIES:
            result=propose(wick_data(),now=NOW+timedelta(hours=4),entry_policy=policy)
            self.assertFalse(result["accepted"],policy)
            plan=propose(plan_data(),now=NOW,entry_policy=policy)
            if plan["accepted"]:
                self.assertGreaterEqual(plan["evidence"]["net_rr"],plan["evidence"]["minimum_rr"])

    def test_combined_applies_both_wick_and_trigger_with_separate_identity(self):
        data=change(trigger_data(),Timeframe.M5,{-1:dict(open=100.22,close=100.25,low=99.95,high=100.28)})
        result=propose(data,now=NOW,entry_policy="combined")
        self.assertTrue(result["accepted"],result)
        changes=result["evidence"]["entry_policy_evidence"]["changes"]
        self.assertIn("candle_body",changes)
        self.assertIn("trigger_structure",changes)


class ForwardEntryLab(unittest.TestCase):
    def test_rejected_main_candidate_is_tested_and_opens_in_isolated_lanes(self):
        with tempfile.TemporaryDirectory() as tmp:
            main=Path(tmp)/"main.db";PaperJournal(main,team_lab=False)
            before=main.read_bytes()
            lab=EntryLab(main);data=wick_data();p=provider(data)
            run_lab(lab,data,p=p)
            report=lab.report(NOW)
            self.assertEqual(report["lanes"]["baseline"]["admitted"],0)
            self.assertEqual(report["lanes"]["candle_confirmation"]["admitted"],1)
            self.assertEqual(report["lanes"]["combined"]["additional_vs_baseline"],1)
            self.assertEqual(before,main.read_bytes())
            self.assertEqual(p.ig.stream.paper_quote.call_count,1)
            p.ig.execution_quality.assert_not_called()
            for lane in lab.journals.values():
                with closing(sqlite3.connect(lane.path)) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM v3_paper_notifications").fetchone()[0],0)

    def test_duplicate_same_candle_does_not_inflate_observations_or_openings(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab=EntryLab(Path(tmp)/"main.db");data=wick_data()
            run_lab(lab,data)
            run_lab(lab,data,now=NOW+timedelta(seconds=1))
            for lane in lab.report(NOW)["lanes"].values():
                self.assertEqual(lane["observations"],1)
                self.assertLessEqual(lane["admitted"],1)

    def test_tracking_continues_when_next_entry_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab=EntryLab(Path(tmp)/"main.db");data=wick_data()
            run_lab(lab,data)
            series=dict(data.series);bars=list(series[Timeframe.M5].candles)
            bars.append(Candle(NOW+timedelta(minutes=5),100.55,100.6,98,98.5))
            series[Timeframe.M5]=replace(series[Timeframe.M5],candles=bars)
            later=replace(data,series=series)
            run_lab(lab,later,now=NOW+timedelta(minutes=15))
            stats=lab.report(NOW+timedelta(minutes=15))["lanes"]["candle_confirmation"]
            self.assertEqual(stats["closed"],1)
            self.assertEqual(stats["open"],0)
            self.assertLess(stats["total_r"],0)
            self.assertEqual(stats["early_stop_losses"],1)
            self.assertEqual(stats["additional_results"]["closed"],1)
            self.assertLess(stats["additional_results"]["total_r"],0)

    def test_exit_bar_start_does_not_claim_an_exact_early_stop_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab=EntryLab(Path(tmp)/"main.db")
            run_lab(lab,wick_data())
            lane=lab.journals["candle_confirmation"]
            with closing(sqlite3.connect(lane.path)) as db,db:
                db.execute("UPDATE v3_paper_trades SET status='CLOSED',net_r=-1,closed_at=?",
                           ((NOW+timedelta(minutes=15)).isoformat(),))
            stats=lab.report(NOW+timedelta(minutes=20))["lanes"]["candle_confirmation"]
            self.assertEqual(stats["closed"],1)
            self.assertEqual(stats["early_stop_losses"],0)

    def test_no_observed_realtime_quote_no_experiment_entry(self):
        for kwargs in (dict(delay="DELAYED"),dict(age=31),dict(market=False)):
            with self.subTest(kwargs=kwargs),tempfile.TemporaryDirectory() as tmp:
                lab=EntryLab(Path(tmp)/"main.db");data=wick_data()
                p=provider(data,**kwargs)
                run_lab(lab,data,p=p)
                self.assertTrue(all(s["admitted"]==0 for s in lab.report(NOW)["lanes"].values()))
                p.ig.execution_quality.assert_not_called()

    def test_spread_calendar_and_news_gates_survive_all_variants(self):
        scenarios=[dict(p=provider(wick_data(),spread=1)),
                   dict(batch=()),
                   dict(news={"verified":True})]
        for kwargs in scenarios:
            with self.subTest(kwargs=list(kwargs)),tempfile.TemporaryDirectory() as tmp:
                lab=EntryLab(Path(tmp)/"main.db")
                run_lab(lab,wick_data(),**kwargs)
                self.assertTrue(all(s["admitted"]==0 for s in lab.report(NOW)["lanes"].values()))

    def test_experiment_cannot_be_routed_to_main_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal=PaperJournal(Path(tmp)/"main.db",team_lab=False)
            with self.assertRaisesRegex(ValueError,"ISOLATION"):
                finalize_snapshot(wick_data(),now=NOW,journal=journal,
                                  instrument_mode=True,entry_policy="combined")

    def test_version_fingerprint_and_paper_identity_enforced_by_reviewer(self):
        from market_analyst.agents.core import Candidate
        from market_analyst.agents.strategy_agent import evaluate
        p=propose(plan_data(),now=NOW,entry_policy="combined")
        c=Candidate(symbol=p["symbol"],side=p["side"],entry=p["entry"],stop=p["stop"],
                    target=p["target"],bid=p["entry"]-.01,ask=p["entry"]+.01,atr=p["atr"],
                    regime=p["regime"],trend=p["trend"],reference_only=True,
                    strategy_id=p["strategy_id"],strategy_evidence=p["evidence"])
        self.assertTrue(evaluate(c).passed)
        self.assertFalse(evaluate(replace(c,reference_only=False)).passed)
        proof=dict(c.strategy_evidence)
        proof["entry_experiment"]=dict(proof["entry_experiment"],fingerprint="changed")
        self.assertFalse(evaluate(replace(c,strategy_evidence=proof)).passed)

    @patch.dict(os.environ, {"PAPER_SCARCITY_EXPERIMENTS_ENABLED": "true"})
    def test_all_48_assets_reach_all_enabled_lanes(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab=EntryLab(Path(tmp)/"main.db")
            for symbol in PROFILES:
                data=plan_data(symbol=symbol)
                run_lab(lab,data)
            report=lab.report(NOW)
            self.assertEqual(report["scan"]["symbols"],48)
            self.assertEqual(report["scan"]["lanes"],len(POLICIES))
            for stats in report["lanes"].values():
                self.assertEqual(stats["observations"],48)
                self.assertEqual(stats["errors"],0)

    def test_report_missing_and_existing_files_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            main=Path(tmp)/"main.db";PaperJournal(main,team_lab=False)
            before=set(Path(tmp).iterdir())
            text=status_text(main,"/girisdeneyleri",now=NOW)
            self.assertIn("Henuz gozlem yok",text)
            self.assertEqual(before,set(Path(tmp).iterdir()))
            lab=EntryLab(main);run_lab(lab,wick_data())
            before={p:p.read_bytes() for p in Path(tmp).glob("*.db")}
            text=status_text(main,"/girisdeneyleri",now=NOW)
            self.assertIn("candle_confirmation",text)
            self.assertIn("ek=1",text)
            self.assertLess(len(text),14000)
            self.assertEqual(before,{p:p.read_bytes() for p in Path(tmp).glob("*.db")})

    def test_new_command_requires_authorized_user(self):
        update={"message":dict(chat={"id":123},text="/girisdeneyleri",date=NOW.timestamp())}
        self.assertEqual(authorized_command(update,123,NOW.timestamp()),"/girisdeneyleri")
        self.assertIsNone(authorized_command(update,999,NOW.timestamp()))


@unittest.skipUnless(importlib.util.find_spec("requests"),"Application dependencies run in CI")
class AppIntegration(unittest.TestCase):
    def test_default_instrument_scan_evaluates_waits_without_touching_main_signal_count(self):
        from market_analyst import app
        from market_analyst.models import Decision,SetupQuality
        with tempfile.TemporaryDirectory() as tmp:
            main=Path(tmp)/"main.db";journal=PaperJournal(main)
            data=wick_data()
            analysis=NS(asset="EUR/USD",decision=Decision.WAIT,setup_quality=SetupQuality.B,confidence=0)
            item=dict(analysis=analysis,snapshot=data,profile=PROFILES["EUR/USD"])
            with patch.dict(os.environ,dict(V3_INSTRUMENT_STRATEGIES_ENABLED="true",
                    V3_REFERENCE_DEMO_ENABLED="true",V2_TELEGRAM_ENABLED="false")),patch.object(
                    app,"datetime",Mock(now=Mock(return_value=NOW))):
                result=app._paper_only_finalization([item],{"WAIT":0},{"B":0},journal=journal,
                    provider=provider(data),calendar_batch=calendar(),news_sources_verified=True,
                    instrument_news={"EUR/USD":clear()})
            self.assertEqual(result["paper_opened"],0)
            stats=read_report(main,now=NOW)
            self.assertEqual(stats["lanes"]["combined"]["admitted"],1)
            with closing(sqlite3.connect(main)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM v3_paper_trades").fetchone()[0],0)


if __name__=="__main__":unittest.main()
