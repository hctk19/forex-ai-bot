"""Persistent UTC-day request accounting for TwelveData."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


class RequestBudgetExhausted(RuntimeError):
    """No request may be sent without exceeding the configured budget."""


@dataclass(frozen=True)
class BudgetSnapshot:
    date: str
    daily_limit: int
    operational_budget: int
    used_today: int
    used_operational: int
    used_reserved: int

    @property
    def remaining_today(self) -> int:
        return max(0, self.daily_limit - self.used_today)

    @property
    def operational_remaining(self) -> int:
        return max(0, self.operational_budget - self.used_operational)

    @property
    def reserved_requests(self) -> int:
        return max(0, self.daily_limit - self.operational_budget)


class RequestBudget:
    """Atomically consumes one budget unit immediately before each HTTP call."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        daily_limit: int | None = None,
        operational_budget: int | None = None,
    ) -> None:
        self.database_path = str(database_path)
        self.daily_limit = int(daily_limit if daily_limit is not None else os.getenv("TWELVEDATA_DAILY_LIMIT", "800"))
        self.operational_budget = int(operational_budget if operational_budget is not None else os.getenv("TWELVEDATA_DAILY_BUDGET", "650"))
        if self.daily_limit <= 0 or self.operational_budget <= 0 or self.operational_budget > self.daily_limit:
            raise ValueError("TwelveData budget must satisfy 0 < operational budget <= daily limit.")
        self.minute_limit = None
        self._initialize()

    def consume(self, *, reserved: bool = False, now: datetime | None = None) -> BudgetSnapshot:
        day = (now or datetime.now(UTC)).date().isoformat()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT used_total, used_operational, used_reserved FROM request_budget WHERE budget_date=?",
                (day,),
            ).fetchone() or (0, 0, 0)
            used_total, used_operational, used_reserved = map(int, row)
            if used_total >= self.daily_limit:
                connection.rollback()
                raise RequestBudgetExhausted("TwelveData hard daily limit exhausted.")
            if not reserved and used_operational >= self.operational_budget:
                connection.rollback()
                raise RequestBudgetExhausted("TwelveData automatic operational budget exhausted.")
            if self.minute_limit is not None:
                minute=(now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M")
                used_minute=connection.execute("SELECT used FROM request_minutes WHERE minute=?",(minute,)).fetchone()
                used_minute=int(used_minute[0]) if used_minute else 0
                if used_minute>=self.minute_limit:
                    connection.rollback()
                    raise RequestBudgetExhausted("TwelveData verified minute limit exhausted.")
                connection.execute("INSERT INTO request_minutes(minute,used) VALUES(?,?) ON CONFLICT(minute) DO UPDATE SET used=excluded.used",
                                   (minute,used_minute+1))
            used_total += 1
            used_reserved += int(reserved)
            used_operational += int(not reserved)
            connection.execute(
                """INSERT INTO request_budget(budget_date,used_total,used_operational,used_reserved)
                VALUES(?,?,?,?) ON CONFLICT(budget_date) DO UPDATE SET
                used_total=excluded.used_total,used_operational=excluded.used_operational,
                used_reserved=excluded.used_reserved""",
                (day, used_total, used_operational, used_reserved),
            )
            connection.commit()
        return self.snapshot(now=now)

    def configure_verified_limits(self, daily_limit, operational_budget, minute_limit, *,
                                  remote_daily_used=0, remote_minute_used=0, now=None):
        """Conservative account usage reconciliation; never reduce persisted usage."""
        if (not all(type(v) is int and v>=0 for v in
                    (daily_limit,operational_budget,minute_limit,remote_daily_used,remote_minute_used))
                or not 0<operational_budget<=daily_limit or minute_limit<=0):
            raise ValueError("Invalid verified TwelveData limits")
        self.daily_limit=daily_limit
        self.operational_budget=operational_budget
        self.minute_limit=minute_limit
        stamp=now or datetime.now(UTC);day=stamp.date().isoformat()
        minute=stamp.strftime("%Y-%m-%dT%H:%M")
        with closing(sqlite3.connect(self.database_path,timeout=30)) as db,db:
            db.execute("BEGIN IMMEDIATE")
            old=db.execute("SELECT used_total,used_operational,used_reserved FROM request_budget WHERE budget_date=?",(day,)).fetchone() or (0,0,0)
            total=max(int(old[0]),remote_daily_used)
            operational=min(total,max(int(old[1]),min(max(0,remote_daily_used-int(old[2])),operational_budget)))
            reserved=total-operational
            db.execute("INSERT INTO request_budget VALUES(?,?,?,?) ON CONFLICT(budget_date) DO UPDATE SET used_total=excluded.used_total,used_operational=excluded.used_operational,used_reserved=excluded.used_reserved",
                       (day,total,operational,reserved))
            old_minute=db.execute("SELECT used FROM request_minutes WHERE minute=?",(minute,)).fetchone()
            db.execute("INSERT INTO request_minutes VALUES(?,?) ON CONFLICT(minute) DO UPDATE SET used=excluded.used",
                       (minute,max(remote_minute_used,int(old_minute[0]) if old_minute else 0)))
            db.execute("DELETE FROM request_minutes WHERE minute<?",(day,))
    
    def snapshot(self, *, now: datetime | None = None) -> BudgetSnapshot:
        day = (now or datetime.now(UTC)).date().isoformat()
        with closing(sqlite3.connect(self.database_path)) as connection:
            row = connection.execute(
                "SELECT used_total, used_operational, used_reserved FROM request_budget WHERE budget_date=?",
                (day,),
            ).fetchone() or (0, 0, 0)
        return BudgetSnapshot(day, self.daily_limit, self.operational_budget, int(row[0]), int(row[1]), int(row[2]))

    def claim_interval(self, key: str, interval_seconds: int, *, now: datetime | None = None) -> bool:
        """Persistently claim a scheduled refresh slot across restarts/processes."""
        timestamp = (now or datetime.now(UTC)).timestamp()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT claimed_at FROM request_schedule WHERE schedule_key=?", (key,)).fetchone()
            if row and timestamp - float(row[0]) < interval_seconds:
                connection.rollback()
                return False
            connection.execute(
                "INSERT INTO request_schedule(schedule_key,claimed_at) VALUES(?,?) ON CONFLICT(schedule_key) DO UPDATE SET claimed_at=excluded.claimed_at",
                (key, timestamp),
            )
            connection.commit()
        return True

    def _initialize(self) -> None:
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS request_budget (
                budget_date TEXT PRIMARY KEY, used_total INTEGER NOT NULL,
                used_operational INTEGER NOT NULL, used_reserved INTEGER NOT NULL)"""
            )
            connection.execute("CREATE TABLE IF NOT EXISTS request_minutes (minute TEXT PRIMARY KEY,used INTEGER NOT NULL)")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS request_schedule (
                schedule_key TEXT PRIMARY KEY, claimed_at REAL NOT NULL)"""
            )

