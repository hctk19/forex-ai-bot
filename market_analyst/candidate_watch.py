"""Observe single-check paper setups and their subsequent closed-bar prices."""
from datetime import UTC, datetime, timedelta
from math import isfinite
import sqlite3


def observe(db, review, evidence, now):
    stamp, price = evidence["watch_bar"]
    bar = datetime.fromisoformat(stamp)
    provider = evidence.get("watch_provider")
    if (not isinstance(provider, str) or not provider.strip() or bar.utcoffset() is None
            or bar + timedelta(minutes=5) > now or not isfinite(price) or price <= 0):
        return
    symbol = review["symbol"]
    profile = evidence["profile_fingerprint"] + "|" + provider.strip().lower()
    db.execute("""CREATE TABLE IF NOT EXISTS v3_candidate_watch(
        symbol TEXT, profile TEXT, model TEXT, side TEXT, bar TEXT, missing TEXT,
        price REAL NOT NULL, confirmed TEXT, move30 REAL, move60 REAL,
        PRIMARY KEY(symbol,profile,model,side,bar))""")
    # A retry or a missing observation must never substitute a later price.
    for minutes, column in ((30, "move30"), (60, "move60")):
        origin = (bar - timedelta(minutes=minutes)).isoformat()
        db.execute(f"""UPDATE v3_candidate_watch SET {column}=
            (CASE side WHEN 'BUY' THEN 1 ELSE -1 END) * (? / price - 1)
            WHERE symbol=? AND profile=? AND bar=? AND {column} IS NULL""",
                   (price, symbol, profile, origin))
    cutoff = (bar - timedelta(minutes=15)).isoformat()
    if review.get("paper_opened"):
        db.execute("""UPDATE v3_candidate_watch SET confirmed=?
            WHERE symbol=? AND profile=? AND model=? AND side=? AND bar>=? AND bar<?
            AND confirmed IS NULL""", (stamp, symbol, profile, evidence.get("setup"),
                                       review.get("side"), cutoff, stamp))
    if "INSTRUMENT_SETUPS_NOT_CONFIRMED" not in (review.get("blockers") or []):
        return
    for attempt in evidence.get("attempts", ()):
        failed = attempt.get("failed")
        if (failed not in (["candle_body"], ["trigger_structure"])
                or attempt.get("model_status") != "ACTIVE"
                or attempt.get("side") not in ("BUY", "SELL")):
            continue
        key = (symbol, profile, attempt["model"], attempt["side"])
        if db.execute("""SELECT 1 FROM v3_candidate_watch WHERE symbol=? AND profile=?
            AND model=? AND side=? AND bar>=? AND bar<=? LIMIT 1""",
                      (*key, cutoff, stamp)).fetchone():
            continue
        db.execute("""INSERT OR IGNORE INTO v3_candidate_watch
            (symbol,profile,model,side,bar,missing,price) VALUES(?,?,?,?,?,?,?)""",
                   (*key, stamp, failed[0], price))
    db.execute("DELETE FROM v3_candidate_watch WHERE bar<?",
               ((now - timedelta(days=30)).isoformat(),))


def summary(db):
    try:
        rows = db.execute("""SELECT missing,COUNT(*),COUNT(confirmed),COUNT(move30),
            AVG(move30),COUNT(move60),AVG(move60) FROM v3_candidate_watch
            GROUP BY missing ORDER BY missing""").fetchall()
    except sqlite3.OperationalError as error:
        if "no such table" in str(error):
            return []
        raise
    def move(value):
        return "bekleniyor" if value is None else f"%{100*value:.3f}"
    active_since = (datetime.now(UTC) - timedelta(minutes=20)).isoformat()
    active = db.execute("""SELECT symbol,side,model,missing,bar FROM v3_candidate_watch
        WHERE confirmed IS NULL AND bar>? ORDER BY bar DESC,symbol LIMIT 15""",
                        (active_since,)).fetchall()
    return [f"IZLE | {symbol} {side} | {model} | eksik={missing} | M5 UTC={bar}"
            for symbol, side, model, missing, bar in active] + [f"{reason} | izlenen={n} | 15 dk icinde paper acilan={opened} | "
            f"30 dk yonlu fiyat hareketi={move(m30)} (n={n30}) | "
            f"60 dk={move(m60)} (n={n60})"
            for reason, n, opened, n30, m30, n60, m60 in rows]
