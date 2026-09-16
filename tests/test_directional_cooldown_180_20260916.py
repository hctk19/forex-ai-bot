"""Three-hour same-symbol/direction cooldown and safe migration regressions."""
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from market_analyst.cooldown import PersistentCooldown


def test_default_three_hour_window_and_direction_history_survives_reversal():
    start = datetime(2026, 9, 16, 8, tzinfo=UTC)
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'state.db'
        cooldown = PersistentCooldown(path)
        assert cooldown.claim('EUR/USD', 'BUY', now=start).allowed
        assert cooldown.claim('EUR/USD', 'SELL', now=start + timedelta(minutes=20)).allowed
        restarted = PersistentCooldown(path)
        assert not restarted.status('EUR/USD', 'BUY', now=start + timedelta(minutes=150)).allowed
        assert not restarted.status('EUR/USD', 'SELL', now=start + timedelta(minutes=150)).allowed
        assert restarted.status('EUR/USD', 'BUY', now=start + timedelta(minutes=180)).allowed
        assert restarted.status('EUR/USD', 'SELL', now=start + timedelta(minutes=200)).allowed


def test_legacy_60_minute_alert_is_extended_to_180_on_upgrade():
    start = datetime(2026, 9, 16, 8, tzinfo=UTC)
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'state.db'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE alert_cooldown(symbol TEXT PRIMARY KEY,decision TEXT NOT NULL,sent_at TEXT NOT NULL,cooldown_until TEXT)')
            db.execute('INSERT INTO alert_cooldown VALUES(?,?,?,?)',
                       ('XAU/USD', 'BUY', start.isoformat(), (start + timedelta(minutes=60)).isoformat()))
        upgraded = PersistentCooldown(path)
        assert upgraded.status('XAU/USD', 'BUY', now=start + timedelta(minutes=90)).remaining_seconds == 90 * 60
        assert not PersistentCooldown(path).claim('XAU/USD', 'BUY', now=start + timedelta(minutes=179)).allowed


def test_failed_delivery_releases_only_its_own_direction():
    start = datetime(2026, 9, 16, 8, tzinfo=UTC)
    with TemporaryDirectory() as folder:
        cooldown = PersistentCooldown(Path(folder) / 'state.db')
        assert cooldown.claim('GER40', 'BUY', now=start).allowed
        assert cooldown.claim('GER40', 'SELL', now=start + timedelta(minutes=1)).allowed
        assert cooldown.release_claim('GER40', 'SELL', claimed_at=start + timedelta(minutes=1))
        assert cooldown.claim('GER40', 'SELL', now=start + timedelta(minutes=2)).allowed
        assert not cooldown.claim('GER40', 'BUY', now=start + timedelta(minutes=2)).allowed
