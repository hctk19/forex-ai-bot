"""Paper repair priority and provenance for the delayed breakout retest."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3

LOG = logging.getLogger(__name__)
RETEST = "confirmed_chase_retest"
MAX_WAIT_BARS = 6


def enabled():
    return os.getenv("PAPER_SCARCITY_EXPERIMENTS_ENABLED", "").strip().lower() == "true"


def repair_streaks(provider, now):
    db_path = getattr(getattr(provider, "analysis_split", None), "path", None)
    if not db_path or not Path(db_path).is_file():
        return {}
    since = int(now.timestamp()) - 1800
    try:
        uri = Path(db_path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='scan_availability'").fetchone():
                return {}
            rows = db.execute("""SELECT stamp,symbol,sample FROM scan_availability
                                WHERE stamp>? AND stamp<? ORDER BY stamp DESC""",
                              (since, int(now.timestamp()))).fetchall()
    except sqlite3.Error:
        LOG.exception("PAPER_REPAIR_PRIORITY_READ_FAILED")
        return {}
    by_symbol = defaultdict(list)
    for stamp, symbol, sample in rows:
        by_symbol[symbol].append((stamp, sample))
    streaks = {}
    if not rows or now.timestamp() - rows[0][0] > 900:
        return streaks
    for symbol, observations in by_symbol.items():
        last = rows[0][0]
        streak = 0
        for stamp, sample in observations:
            if last - stamp > 900 or sample != "MISSED":
                break
            streak += 1
            last = stamp
        if observations[0][0] == rows[0][0] and streak >= 2:
            streaks[symbol] = min(streak, 3)  # Equal long streaks use the normal rotation.
    return streaks


def earlier_chase_skips(db, symbol, candle):
    start = candle - timedelta(minutes=5 * MAX_WAIT_BARS)
    close = candle + timedelta(minutes=5)
    rows = db.execute("""SELECT candle_at,blockers FROM entry_observations
                          WHERE policy='baseline' AND symbol=? AND opened=0 AND decision='WAIT'
                            AND candle_at>=? AND candle_at<? AND at<?""",
                      (symbol, start.isoformat(), candle.isoformat(), close.isoformat()))
    return frozenset(stamp for stamp, blockers in rows
                     if {"STRATEGY_EXPANSION_OR_CHASE", "OBSERVED_ENTRY_MOVED_TOO_FAR"}
                     .intersection(json.loads(blockers or "[]")))


def confirmed_retest_checks(bars, index, side, level, opening, prior_skips):
    breakout = bars[index]
    last = bars[-1]
    in_window = opening is None or breakout.timestamp.isoformat() >= (datetime.fromisoformat(opening["session_start"]) + timedelta(minutes=30)).isoformat()
    after_break = bars[index + 1:]
    return dict(
        prior_baseline_chase_skip=breakout.timestamp.isoformat() in prior_skips,
        breakout_after_range=in_window,
        fresh_exact_retest=1 <= len(after_break) <= MAX_WAIT_BARS
        and last.low <= level <= last.high
        and all(side * (bar.close - level) > 0 for bar in after_break)
        and not any(bar.low <= level <= bar.high for bar in after_break[:-1]),
    )
