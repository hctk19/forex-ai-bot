"""Passive M5/M15 continuity measurements from the candles the scanner uses."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import logging
import os
import sqlite3
from zoneinfo import ZoneInfo

from .quiet_hours import quiet_seconds

LOG = logging.getLogger(__name__)
ISTANBUL = ZoneInfo("Europe/Istanbul")
STEPS = {"5m": 300, "15m": 900}
GRACE_SECONDS = 60

SCHEMA = """
CREATE TABLE IF NOT EXISTS candle_continuity (
    day TEXT NOT NULL, symbol TEXT NOT NULL, timeframe TEXT NOT NULL,
    candle_open INTEGER NOT NULL, first_check INTEGER NOT NULL,
    state TEXT NOT NULL, seen_at INTEGER, evidence TEXT NOT NULL,
    PRIMARY KEY (symbol, timeframe, candle_open)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS candle_continuity_day ON candle_continuity(day);
"""


def enabled():
    return os.getenv("PAPER_CANDLE_CONTINUITY_ENABLED", "").strip().lower() in {"1", "true"}


def _closed_stamps(health):
    return {int(datetime.fromisoformat(stamp).timestamp())
            for stamp in health.get("continuity_closed_stamps", ())}


def _observation(symbol, timeframe, seconds, market, health, broker, repair, now, unavailable):
    checked = int(now.timestamp())
    slot = (checked - GRACE_SECONDS) // seconds * seconds - seconds
    start = datetime.fromtimestamp(slot, UTC)
    end = start + timedelta(seconds=seconds)
    if quiet_seconds(now) or quiet_seconds(start) or quiet_seconds(end - timedelta(seconds=1)):
        return None
    reason = health.get("reason") or "NO_HEALTH_RESULT"
    known_series = "continuity_closed_stamps" in health
    stamps = _closed_stamps(health)
    if market == "CLOSED":
        state = "BROKER_CLOSED"
    elif market != "OPEN":
        state = "MARKET_UNKNOWN"
    elif slot in stamps:
        state = "PRESENT"
    elif known_series or (health and health.get("available") is False):
        state = "MISSING"
        if known_series and not reason.startswith(("STRATEGY_STALE_", "STRATEGY_RECENT_DATA_GAP_")):
            reason = "EXPECTED_CLOSED_CANDLE_ABSENT"
    else:
        state = "DATA_UNVERIFIED"
    evidence = dict(reason=reason, latest=health.get("candle_at"), provider=health.get("provider"),
                    market_source=broker.get("source"), market_checked_at=broker.get("checked_at"),
                    repair=repair.get("status"), unavailable_cause=unavailable, gaps=health.get("recent_gaps", []))
    return (end.astimezone(ISTANBUL).date().isoformat(), symbol, timeframe, slot,
            checked, state, checked if state == "PRESENT" else None, json.dumps(evidence))


def record(path, rows, now):
    """Rows contain market state, series health and repair evidence from existing reads."""
    if quiet_seconds(now):
        return
    today = now.astimezone(ISTANBUL).date()
    changes = []
    recoveries = []
    with closing(sqlite3.connect(path, timeout=2)) as db:
        db.executescript(SCHEMA)
        with db:
            for symbol, market, health, broker, repair, evaluated_at, unavailable in rows:
                checked = int(evaluated_at.timestamp())
                for timeframe, seconds in STEPS.items():
                    info = health.get(timeframe) or {}
                    observation = _observation(symbol, timeframe, seconds, market, info, broker,
                                               repair, evaluated_at, unavailable)
                    if observation:
                        cursor = db.execute("""
                            INSERT INTO candle_continuity VALUES(?,?,?,?,?,?,?,?)
                            ON CONFLICT(symbol,timeframe,candle_open) DO UPDATE SET
                                first_check=excluded.first_check, state=excluded.state,
                                seen_at=excluded.seen_at, evidence=excluded.evidence
                            WHERE candle_continuity.state IN ('MARKET_UNKNOWN','DATA_UNVERIFIED')
                              AND excluded.state IN ('PRESENT','MISSING')
                            """, observation)
                        if cursor.rowcount and observation[5] in {"MISSING", "DATA_UNVERIFIED"}:
                            changes.append(observation)
                    stamps = _closed_stamps(info)
                    if stamps:
                        for slot, first_check in db.execute("""
                            SELECT candle_open,first_check FROM candle_continuity
                            WHERE symbol=? AND timeframe=? AND candle_open BETWEEN ? AND ?
                              AND state='MISSING' AND seen_at IS NULL
                            """, (symbol, timeframe, min(stamps), max(stamps))).fetchall():
                            if slot in stamps:
                                db.execute("""UPDATE candle_continuity SET seen_at=?
                                    WHERE symbol=? AND timeframe=? AND candle_open=?""",
                                    (checked, symbol, timeframe, slot))
                                recoveries.append((symbol, timeframe, slot, checked - first_check))
            db.execute("DELETE FROM candle_continuity WHERE day<?",
                       ((today - timedelta(days=7)).isoformat(),))
    for day, symbol, timeframe, slot, stamp, state, _, evidence in changes:
        LOG.info("PAPER_CANDLE_SLOT | %s", json.dumps(dict(
            day=day, symbol=symbol, timeframe=timeframe, candle_open_epoch=slot,
            checked_epoch=stamp, state=state, **json.loads(evidence))))
    for symbol, timeframe, slot, delay in recoveries:
        LOG.info("PAPER_CANDLE_RECOVERED | symbol=%s | timeframe=%s | candle_open_epoch=%s | since_first_miss_seconds=%s",
                 symbol, timeframe, slot, delay)


def daily(path, day):
    """One denominator per symbol and timeframe, limited to tested broker-open slots."""
    with closing(sqlite3.connect(path, timeout=2)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='candle_continuity'").fetchone():
            return {}
        results = db.execute("""
            SELECT symbol,timeframe,
                   SUM(state='PRESENT'), SUM(state='MISSING'),
                   SUM(state='MISSING' AND seen_at IS NOT NULL),
                   SUM(state='BROKER_CLOSED'), SUM(state='MARKET_UNKNOWN'),
                   SUM(state='DATA_UNVERIFIED')
            FROM candle_continuity WHERE day=? GROUP BY symbol,timeframe ORDER BY symbol,timeframe
            """, (day,)).fetchall()
    report = {}
    for symbol, tf, present, missing, recovered, closed, unknown, unverified in results:
        tested = present + missing
        report.setdefault(symbol, {})[tf] = dict(
            tested_open=tested, present_first_check=present, missing_first_check=missing,
            recovered=recovered, unresolved=missing - recovered, broker_closed=closed,
            market_unknown=unknown, data_unverified=unverified,
            continuity_pct=round(100 * present / tested, 2) if tested else None)
    return report
