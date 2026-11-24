"""Real agent vetoes remain visible; passed checks are not paper trades or learning."""
from contextlib import closing
from datetime import UTC,datetime,timedelta
import json,sqlite3
import unittest
from market_analyst.instrument_journal import initialize,record_review,notes_report
from market_analyst.assets import PROFILES
NOW=datetime(2026,11,24,18,52,tzinfo=UTC)

class ResearchNotes(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:");initialize(self.db)
        self.addCleanup(self.db.close)
    def review(self,symbol="USD/CHF",blockers=None,findings=None,opened=False):
        return dict(symbol=symbol,strategy_id="instrument_v1_"+symbol.replace("/",""),
            decision="PAPER_CANDIDATE" if opened else "WAIT",paper_opened=opened,
            blockers=blockers or [],findings=findings or [],
            strategy_evidence=dict(setup="INSTRUMENT_MODELS",checks={}),
            calendar_evidence=dict(status="unknown",age_seconds=601))
    def text(self):return "\n".join(notes_report(self.db))
    def test_session_reason_is_preserved_and_blank_failure_line_is_not_invented(self):
        record_review(self.db,self.review(blockers=["INSTRUMENT_INACTIVE_SESSION"]),NOW)
        raw=json.loads(self.db.execute("SELECT payload FROM v3_agent_research_notes").fetchone()[0])
        self.assertEqual(raw["reason"],"INSTRUMENT_INACTIVE_SESSION")
        self.assertIn("Aktif seans disinda",self.text())
        self.assertIn("Teknik kosul listesi yok",self.text())
        self.assertNotIn("SETUP_NOT_CONFIRMED",self.text())
    def test_passed_role_does_not_collect_outcomes_for_a_blocked_candidate(self):
        fs=[dict(agent="strategy",passed=True,reason="INSTRUMENT_MODEL_CONFIRMED",metrics={}),
            dict(agent="macro_news",passed=False,reason="NEWS_STATUS_UNVERIFIED",metrics={}),
            dict(agent="execution",passed=False,reason="SPREAD_TOO_LARGE_RELATIVE_TO_STOP",
                 metrics=dict(spread_to_stop=.2))]
        record_review(self.db,self.review(blockers=["NEWS_STATUS_UNVERIFIED","SPREAD_TOO_LARGE_RELATIVE_TO_STOP"],findings=fs),NOW)
        text=self.text()
        self.assertIn("Ekonomik takvim/haber",text)
        self.assertIn("Spread / stop orani yuksek",text)
        self.assertIn("%20.00",text)
        self.assertIn("Islem acilmadi",text)
        self.assertIn("Gecen: strategy | Reddeden: macro_news, execution",text)
        raw=json.loads(self.db.execute("SELECT payload FROM v3_agent_research_notes WHERE agent='strategy'").fetchone()[0])
        self.assertEqual(raw["research_action"],"WAIT_FOR_OTHER_REVIEWERS")
    def test_actual_admitted_position_can_collect_its_forward_outcome(self):
        fs=[dict(agent="strategy",passed=True,reason="INSTRUMENT_MODEL_CONFIRMED",metrics={})]
        record_review(self.db,self.review(findings=fs,opened=True),NOW)
        raw=json.loads(self.db.execute("SELECT payload FROM v3_agent_research_notes").fetchone()[0])
        self.assertEqual(raw["research_action"],"TRACK_ADMITTED_PAPER_OUTCOME")
        self.assertIn("PAPER ACILDI",self.text())
    def test_old_generic_records_are_rendered_using_their_actual_blocker(self):
        item=dict(reason="SETUP_NOT_CONFIRMED",decision="WAIT",passed=False,
            blockers=["INSTRUMENT_INACTIVE_SESSION"],failed_checks=[],research_action="OLD")
        self.db.execute("INSERT INTO v3_agent_research_notes VALUES(?,?,?,?,?,?,?)",
            ("2026-11-24","CHF/JPY","instrument_v1_CHFJPY","strategy","EVIDENCE_REVIEW",NOW.isoformat(),json.dumps(item)))
        self.assertIn("Aktif seans disinda",self.text())
        self.assertNotIn("SETUP_NOT_CONFIRMED",self.text())
    def test_48_instruments_and_busy_full_reviews_stay_in_telegram_budget(self):
        for index,symbol in enumerate(PROFILES):
            fs=[dict(agent=agent,passed=agent not in {"macro_news","execution"},
                reason="PASS" if agent not in {"macro_news","execution"} else "NEWS_STATUS_UNVERIFIED",metrics={})
                for agent in ["market_scanner","strategy","macro_news","execution","risk_manager","trade_manager","performance"]]
            r=self.review(symbol,["NEWS_STATUS_UNVERIFIED","SPREAD_TOO_LARGE_RELATIVE_TO_STOP","GROUP_SPREAD_THRESHOLD"],fs)
            r["strategy_evidence"]["checks"]={name:False for name in ["mtf_alignment","h1_direction","h1_efficiency","two_closed_reclaims","candle_body"]}
            record_review(self.db,r,NOW+timedelta(microseconds=index))
        text=self.text()
        self.assertLess(len(text),13700)
        for symbol in PROFILES:self.assertIn(symbol+" |",text)
        self.assertEqual(text.count(" | BEKLE |"),48)
    def test_newer_early_rejection_does_not_show_old_full_approval(self):
        fs=[dict(agent="strategy",passed=True,reason="PASS",metrics={})]
        record_review(self.db,self.review(findings=fs,opened=True),NOW)
        record_review(self.db,self.review(blockers=["INSTRUMENT_INACTIVE_SESSION"]),NOW+timedelta(minutes=5))
        self.assertNotIn("PAPER ACILDI",self.text())
        self.assertIn("Aktif seans disinda",self.text())
    def test_full_veto_review_gets_priority_over_later_technical_rejections(self):
        fs=[dict(agent="strategy",passed=True,reason="PASS",metrics={}),
            dict(agent="execution",passed=False,reason="SPREAD_TOO_LARGE_RELATIVE_TO_STOP",metrics={})]
        record_review(self.db,self.review(findings=fs,blockers=["SPREAD_TOO_LARGE_RELATIVE_TO_STOP"]),NOW)
        record_review(self.db,self.review("EUR/USD",["INSTRUMENT_SETUPS_NOT_CONFIRMED"]),NOW+timedelta(seconds=1))
        text=self.text()
        self.assertLess(text.index("USD/CHF |"),text.index("EUR/USD |"))

if __name__=="__main__":unittest.main()
