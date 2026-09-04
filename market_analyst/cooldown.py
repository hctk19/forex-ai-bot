"""SQLite-backed alert cooldown shared by every scanner process."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path


@dataclass(frozen=True)
class CooldownStatus:
    allowed: bool
    last_direction: str | None = None
    last_alert_at: datetime | None = None
    cooldown_until: datetime | None = None
    remaining_seconds: int = 0


class PersistentCooldown:
    def __init__(self, database_path: str | Path, minutes: int = 60) -> None:
        self.database_path = str(database_path)
        self.duration = timedelta(minutes=max(0, minutes))
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS alert_cooldown (
                symbol TEXT PRIMARY KEY,decision TEXT NOT NULL,sent_at TEXT NOT NULL,
                cooldown_until TEXT)"""
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(alert_cooldown)")}
            if "cooldown_until" not in columns:
                connection.execute("ALTER TABLE alert_cooldown ADD COLUMN cooldown_until TEXT")
            legacy = connection.execute(
                "SELECT symbol,sent_at FROM alert_cooldown WHERE cooldown_until IS NULL"
            ).fetchall()
            for symbol, sent_at in legacy:
                expires = datetime.fromisoformat(sent_at) + self.duration
                connection.execute(
                    "UPDATE alert_cooldown SET cooldown_until=? WHERE symbol=?",
                    (expires.isoformat(), symbol),
                )

    def allows(self, symbol: str, decision: str, *, now: datetime | None = None) -> bool:
        """Block duplicate same-direction alerts, not a genuinely new reversal setup."""
        return self.status(symbol, decision=decision, now=now).allowed

    def status(
        self, symbol: str, decision: str | None = None, *, now: datetime | None = None,
    ) -> CooldownStatus:
        now = _as_utc(now or datetime.now(UTC))
        with closing(sqlite3.connect(self.database_path)) as connection:
            row = connection.execute(
                "SELECT decision,sent_at,cooldown_until FROM alert_cooldown WHERE symbol=?",
                (symbol,),
            ).fetchone()
        if not row:
            return CooldownStatus(True)
        # A cooldown is duplicate-delivery protection.  An opposite direction is
        # a materially different setup and must be allowed back through the full
        # deterministic + web + AI pipeline.
        if decision is not None and str(row[0]).upper() != str(decision).upper():
            sent_at = _as_utc(datetime.fromisoformat(row[1]))
            cooldown_until = (
                _as_utc(datetime.fromisoformat(row[2]))
                if row[2] else sent_at + self.duration
            )
            return CooldownStatus(True, row[0], sent_at, cooldown_until, 0)
        sent_at = _as_utc(datetime.fromisoformat(row[1]))
        cooldown_until = _as_utc(datetime.fromisoformat(row[2])) if row[2] else sent_at + self.duration
        remaining = max(0, int((cooldown_until - now).total_seconds()))
        return CooldownStatus(
            now >= cooldown_until, row[0], sent_at, cooldown_until, remaining,
        )

    def mark_sent(self, symbol: str, decision: str, *, now: datetime | None = None) -> None:
        now = _as_utc(now or datetime.now(UTC))
        cooldown_until = now + self.duration
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO alert_cooldown(symbol,decision,sent_at,cooldown_until)
                VALUES(?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
                decision=excluded.decision,sent_at=excluded.sent_at,
                cooldown_until=excluded.cooldown_until""",
                (symbol, decision, now.isoformat(), cooldown_until.isoformat()),
            )

    def claim(
        self, symbol: str, decision: str, *, now: datetime | None = None,
        minimum_minutes: int = 0,
    ) -> CooldownStatus:
        """Atomically reserve a symbol before an external alert is sent.

        A plain ``status`` followed by ``mark_sent`` leaves a race window in
        which two scanner paths can both send the same alert.  This method
        serializes the read/update in SQLite and optionally enforces a longer
        minimum window for controlled quota signals.
        """
        now = _as_utc(now or datetime.now(UTC))
        duration = max(
            self.duration,
            timedelta(minutes=max(0, int(minimum_minutes))),
        )
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT decision,sent_at,cooldown_until FROM alert_cooldown WHERE symbol=?",
                (symbol,),
            ).fetchone()
            if row:
                sent_at = _as_utc(datetime.fromisoformat(row[1]))
                cooldown_until = (
                    _as_utc(datetime.fromisoformat(row[2]))
                    if row[2] else sent_at + self.duration
                )
                if now < cooldown_until and str(row[0]).upper() == str(decision).upper():
                    connection.rollback()
                    return CooldownStatus(
                        False, row[0], sent_at, cooldown_until,
                        max(0, int((cooldown_until - now).total_seconds())),
                    )
            cooldown_until = now + duration
            connection.execute(
                """INSERT INTO alert_cooldown(symbol,decision,sent_at,cooldown_until)
                VALUES(?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
                decision=excluded.decision,sent_at=excluded.sent_at,
                cooldown_until=excluded.cooldown_until""",
                (symbol, decision, now.isoformat(), cooldown_until.isoformat()),
            )
            connection.commit()
        return CooldownStatus(
            True, decision, now, cooldown_until,
            max(0, int((cooldown_until - now).total_seconds())),
        )

    def release_claim(
        self, symbol: str, decision: str, *, claimed_at: datetime,
    ) -> bool:
        """Release only the exact reservation owned by a failed sender."""
        claimed_at = _as_utc(claimed_at)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            deleted = connection.execute(
                """DELETE FROM alert_cooldown
                WHERE symbol=? AND decision=? AND sent_at=?""",
                (symbol, decision, claimed_at.isoformat()),
            ).rowcount
        return bool(deleted)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
