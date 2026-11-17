"""Persistent paper lifecycle and evidence-based entry safeguards."""
from dataclasses import replace
from datetime import timedelta
import sqlite3
import unittest

import test_v3_runtime as fixtures
from market_analyst.agents.runtime import PaperJournal
from market_analyst.agents import market_scanner


class UnlimitedTrackingTests(unittest.TestCase):
    setUp = fixtures.RuntimeTests.setUp
    open = fixtures.RuntimeTests.open
    bar = fixtures.RuntimeTests.bar

    def test_tp_after_four_hours_and_restart(self):
        self.open()
        again = PaperJournal(self.journal.path)
        again.observe('TEST', (self.bar(61, high=104),), self.now+timedelta(hours=6))
        self.assertEqual(again.metrics()['total_r'], 3)

    def test_sl_after_four_hours(self):
        self.open()
        self.journal.observe('TEST', (self.bar(61, low=98),), self.now+timedelta(hours=6))
        self.assertEqual(self.journal.metrics()['total_r'], -1)

    def test_partial_can_continue_next_day(self):
        self.open(replace(self.c, target2=105))
        self.journal.observe('TEST', (self.bar(1, low=100.5, high=103.1, opened=101),), self.now+timedelta(minutes=10))
        self.journal.observe('TEST', (self.bar(300, low=101, high=106, opened=102),), self.now+timedelta(days=2))
        self.assertEqual(self.journal.metrics()['total_r'], 4)

    def test_legacy_expired_resumed_once_without_duplicate_notification(self):
        self.open()
        with sqlite3.connect(self.journal.path) as db:
            db.execute("UPDATE v3_paper_trades SET status='EXPIRED',closed_at=?", (self.now.isoformat(),))
        again = PaperJournal(self.journal.path)
        PaperJournal(self.journal.path)
        self.assertEqual(again.metrics()['open'], 1)
        self.assertFalse(self.open())
        with sqlite3.connect(self.journal.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM v3_paper_events WHERE event='TAKIP_YENIDEN_BASLADI'").fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM v3_paper_notifications').fetchone()[0], 0)
        again.observe('TEST', (self.bar(61, high=104),), self.now+timedelta(hours=6))
        self.assertEqual(again.metrics()['total_r'], 3)

    def test_old_timeout_and_new_open_same_symbol_can_both_be_tracked(self):
        self.open()
        with sqlite3.connect(self.journal.path) as db:
            db.execute("UPDATE v3_paper_trades SET status='EXPIRED'")
            db.execute("UPDATE v3_paper_trades SET opened_at=?", ((self.now-timedelta(days=1)).isoformat(),))
        self.assertTrue(self.open())
        again = PaperJournal(self.journal.path)
        self.assertEqual(again.metrics()['open'], 2)
        again.observe('TEST', (self.bar(1, high=104),), self.now+timedelta(minutes=10))
        self.assertEqual(again.metrics()['sample'], 2)

    def test_directional_cooldown_after_stop(self):
        self.open()
        self.journal.observe('TEST', (self.bar(1, low=98),), self.now+timedelta(minutes=10))
        from market_analyst.agents.supervisor import review_candidate
        self.assertFalse(self.journal.open(self.c, review_candidate(self.c), self.now+timedelta(hours=2)))
        self.assertTrue(self.journal.open(self.c, review_candidate(self.c), self.now+timedelta(hours=4)))

    def test_reference_rejects_previous_m5_cycle(self):
        c = replace(self.c, reference_only=True, quote_age_seconds=301)
        self.assertEqual(market_scanner.evaluate(c).reason, 'STALE_QUOTE')
        self.assertTrue(market_scanner.evaluate(replace(c, quote_age_seconds=300)).passed)

