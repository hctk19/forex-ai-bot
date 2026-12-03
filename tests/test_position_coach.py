from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3
import tempfile
import unittest

from market_analyst.agents.runtime import PaperJournal
from market_analyst.agents.position_coach import context
from market_analyst.models import Candle


class PositionCoachTests(unittest.TestCase):
    def test_closed_bar_updates_lessons_once_and_preserves_levels(self):
        now = datetime(2026, 11, 25, 10, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "paper.db"
            journal = PaperJournal(path, team_lab=False)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("""INSERT INTO v3_paper_trades
                    (symbol,side,opened_at,entry,stop,original_stop,tp1,review_json)
                    VALUES ('EUR/USD','BUY',?,100,99,99,104,'{"strategy_id":"setup"}')""", (now.isoformat(),))
            bar = Candle(now, 100, 101.2, 99.9, 100.2)
            journal.observe("EUR/USD", [bar], now + timedelta(minutes=5))
            with closing(sqlite3.connect(path)) as db:
                note, = context(db, "EUR/USD")
                self.assertIn("Kar koruma", note["note"])
                self.assertAlmostEqual(note["close_r"], .2)
            final = Candle(now + timedelta(minutes=5), 100.2, 100.3, 98.8, 99)
            for _ in range(2):
                journal.observe("EUR/USD", [bar, final], now + timedelta(minutes=10))
            PaperJournal(path, team_lab=False)
            with closing(sqlite3.connect(path)) as db:
                note, = context(db, "EUR/USD", side="BUY", strategy="setup")
                self.assertEqual(note["result_r"], -1)
                self.assertIn("kismi kar", note["note"])
                self.assertEqual(note["measured"], 1)
                self.assertEqual(db.execute("SELECT stop,tp1 FROM v3_paper_trades").fetchone(), (99,104))
                self.assertEqual(context(db, "EUR/USD", side="SELL"), [])
