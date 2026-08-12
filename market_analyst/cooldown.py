"""SQLite-backed alert cooldown shared by every scanner process."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path


class PersistentCooldown:
    def __init__(self, database_path: str | Path, minutes: int = 60) -> None:
        self.database_path = str(database_path)
        self.duration = timedelta(minutes=minutes)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute("CREATE TABLE IF NOT EXISTS alert_cooldown (symbol TEXT PRIMARY KEY, decision TEXT NOT NULL, sent_at TEXT NOT NULL)")

    def allows(self, symbol: str, decision: str, *, now: datetime | None = None) -> bool:
        now = now or datetime.now(UTC)
        with closing(sqlite3.connect(self.database_path)) as connection:
            row = connection.execute("SELECT decision, sent_at FROM alert_cooldown WHERE symbol = ?", (symbol,)).fetchone()
        if not row:
            return True
        sent_at = datetime.fromisoformat(row[1])
        return row[0] != decision or now - sent_at >= self.duration

    def mark_sent(self, symbol: str, decision: str, *, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                "INSERT INTO alert_cooldown(symbol, decision, sent_at) VALUES (?, ?, ?) ON CONFLICT(symbol) DO UPDATE SET decision=excluded.decision, sent_at=excluded.sent_at",
                (symbol, decision, now.isoformat()),
            )
