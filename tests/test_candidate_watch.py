from datetime import UTC, datetime, timedelta
import sqlite3
import unittest

from market_analyst.candidate_watch import observe, summary


class CandidateWatchTests(unittest.TestCase):
    def test_repeat_confirmation_and_forward_prices(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        start = datetime(2026, 12, 2, 14, tzinfo=UTC)
        review = dict(symbol="XAU/USD", side="SELL",
                      blockers=["INSTRUMENT_SETUPS_NOT_CONFIRMED"])
        evidence = dict(watch_provider="ig", profile_fingerprint="p", setup="pullback", attempts=[
            dict(model_status="ACTIVE", model="pullback", side="SELL", failed=["candle_body"])])
        for minute, price in ((0,100),(0,100),(5,99),(15,99),(30,98),(65,97)):
            now = start + timedelta(minutes=minute)
            if minute >= 15:
                review.update(paper_opened=minute == 15, blockers=[])
            evidence["watch_bar"] = (now.isoformat(), price)
            observe(db, review, evidence, now + timedelta(minutes=5))
        evidence["watch_provider"] = "yfinance"
        later = start + timedelta(minutes=60)
        evidence["watch_bar"] = (later.isoformat(), 80)
        observe(db, review, evidence, later + timedelta(minutes=5))
        rows = db.execute("SELECT confirmed,move30,move60 FROM v3_candidate_watch").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], (start + timedelta(minutes=15)).isoformat())
        self.assertAlmostEqual(rows[0][1], .02)
        self.assertIsNone(rows[0][2])
        self.assertTrue(summary(db))

    def test_legacy_database(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        self.assertEqual(summary(db), [])
