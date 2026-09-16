"""SQLite-backed, direction-specific alert cooldown shared by scanner processes."""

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
    def __init__(self, database_path: str | Path, minutes: int = 180) -> None:
        self.database_path = str(database_path)
        self.duration = timedelta(minutes=max(0, int(minutes)))
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            # Keep legacy data readable; old installations stored only the latest
            # direction per symbol and lost BUY history after a SELL reversal.
            connection.execute(
                """CREATE TABLE IF NOT EXISTS alert_cooldown (
                symbol TEXT PRIMARY KEY,decision TEXT NOT NULL,sent_at TEXT NOT NULL,
                cooldown_until TEXT)"""
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(alert_cooldown)")}
            if "cooldown_until" not in columns:
                connection.execute("ALTER TABLE alert_cooldown ADD COLUMN cooldown_until TEXT")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS alert_cooldown_direction (
                symbol TEXT NOT NULL, decision TEXT NOT NULL,
                sent_at TEXT NOT NULL, cooldown_until TEXT NOT NULL,
                PRIMARY KEY(symbol,decision))"""
            )
            # Migrate existing alerts idempotently. Increasing the default from
            # 60 to 180 minutes must also protect signals sent before deployment;
            # do not shorten a previously longer window.
            for symbol, decision, sent_at, old_until in connection.execute(
                "SELECT symbol,decision,sent_at,cooldown_until FROM alert_cooldown"
            ).fetchall():
                sent = _as_utc(datetime.fromisoformat(sent_at))
                original = _as_utc(datetime.fromisoformat(old_until)) if old_until else sent
                expires = max(original, sent + self.duration)
                existing = connection.execute(
                    "SELECT sent_at,cooldown_until FROM alert_cooldown_direction "
                    "WHERE symbol=? AND decision=?", (symbol, decision.upper()),
                ).fetchone()
                if existing:
                    existing_sent = _as_utc(datetime.fromisoformat(existing[0]))
                    if existing_sent >= sent:
                        # The directional row is newer; never overwrite it with
                        # older legacy state after a subsequent reversal.
                        continue
                connection.execute(
                    """INSERT INTO alert_cooldown_direction(symbol,decision,sent_at,cooldown_until)
                    VALUES(?,?,?,?) ON CONFLICT(symbol,decision) DO UPDATE SET
                    sent_at=excluded.sent_at,cooldown_until=excluded.cooldown_until""",
                    (symbol, decision.upper(), sent.isoformat(), expires.isoformat()),
                )

    def allows(self, symbol: str, decision: str, *, now: datetime | None = None) -> bool:
        return self.status(symbol, decision=decision, now=now).allowed

    def status(
        self, symbol: str, decision: str | None = None, *, now: datetime | None = None,
    ) -> CooldownStatus:
        now = _as_utc(now or datetime.now(UTC))
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection:
            if decision is None:
                row = connection.execute(
                    "SELECT decision,sent_at,cooldown_until FROM alert_cooldown_direction "
                    "WHERE symbol=? ORDER BY sent_at DESC LIMIT 1", (symbol,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT decision,sent_at,cooldown_until FROM alert_cooldown_direction "
                    "WHERE symbol=? AND decision=?", (symbol, str(decision).upper()),
                ).fetchone()
        return self._row_status(row, now)

    @staticmethod
    def _row_status(row, now: datetime) -> CooldownStatus:
        if not row:
            return CooldownStatus(True)
        sent_at = _as_utc(datetime.fromisoformat(row[1]))
        until = _as_utc(datetime.fromisoformat(row[2]))
        return CooldownStatus(
            now >= until, row[0], sent_at, until,
            max(0, int((until - now).total_seconds())),
        )

    def mark_sent(self, symbol: str, decision: str, *, now: datetime | None = None) -> None:
        now = _as_utc(now or datetime.now(UTC))
        until = now + self.duration
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            self._upsert(connection, symbol, decision, now, until)

    @staticmethod
    def _upsert(connection, symbol: str, decision: str, now: datetime, until: datetime) -> None:
        direction = str(decision).upper()
        connection.execute(
            """INSERT INTO alert_cooldown_direction(symbol,decision,sent_at,cooldown_until)
            VALUES(?,?,?,?) ON CONFLICT(symbol,decision) DO UPDATE SET
            sent_at=excluded.sent_at,cooldown_until=excluded.cooldown_until""",
            (symbol, direction, now.isoformat(), until.isoformat()),
        )
        # Maintain the legacy table for older monitoring/reporting consumers.
        connection.execute(
            """INSERT INTO alert_cooldown(symbol,decision,sent_at,cooldown_until)
            VALUES(?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
            decision=excluded.decision,sent_at=excluded.sent_at,
            cooldown_until=excluded.cooldown_until""",
            (symbol, direction, now.isoformat(), until.isoformat()),
        )

    def claim(
        self, symbol: str, decision: str, *, now: datetime | None = None,
        minimum_minutes: int = 0,
    ) -> CooldownStatus:
        """Atomically claim a (symbol, direction) slot before Telegram delivery."""
        now = _as_utc(now or datetime.now(UTC))
        duration = max(self.duration, timedelta(minutes=max(0, int(minimum_minutes))))
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT decision,sent_at,cooldown_until FROM alert_cooldown_direction "
                "WHERE symbol=? AND decision=?", (symbol, str(decision).upper()),
            ).fetchone()
            status = self._row_status(row, now)
            if not status.allowed:
                connection.rollback()
                return status
            until = now + duration
            self._upsert(connection, symbol, decision, now, until)
            connection.commit()
        return CooldownStatus(True, str(decision).upper(), now, until, int(duration.total_seconds()))

    def release_claim(
        self, symbol: str, decision: str, *, claimed_at: datetime,
    ) -> bool:
        """Release only this exact failed send; preserve other-direction claims."""
        claimed_at = _as_utc(claimed_at)
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
            deleted = connection.execute(
                "DELETE FROM alert_cooldown_direction WHERE symbol=? AND decision=? AND sent_at=?",
                (symbol, str(decision).upper(), claimed_at.isoformat()),
            ).rowcount
            if deleted:
                connection.execute(
                    "DELETE FROM alert_cooldown WHERE symbol=? AND decision=? AND sent_at=?",
                    (symbol, str(decision).upper(), claimed_at.isoformat()),
                )
        return bool(deleted)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
