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
    db.execute("""CREATE TABLE IF NOT EXISTS v3_candidate_checks (
        symbol TEXT, profile TEXT, model TEXT, side TEXT, bar TEXT, missing TEXT,
        price REAL, atr REAL, last_seen TEXT, path TEXT, confirmed TEXT,
        PRIMARY KEY(symbol,profile,model,side,bar))""")
    db.execute("CREATE INDEX IF NOT EXISTS v3_candidate_checks_bar ON v3_candidate_checks(bar)")
    db.execute("""CREATE INDEX IF NOT EXISTS v3_candidate_checks_pending
        ON v3_candidate_checks(symbol,profile,bar) WHERE path IS NULL""")
    rows = db.execute("""SELECT model,side,bar,price,atr,last_seen FROM v3_candidate_checks
        WHERE symbol=? AND profile=? AND bar<? AND path IS NULL""",(symbol,profile,stamp)).fetchall()
    observed_range = evidence.get("watch_range")
    for model,side,origin,entry,atr,previous in rows:
        age=(bar-datetime.fromisoformat(origin)).total_seconds()
        gap=(bar-datetime.fromisoformat(previous)).total_seconds()
        outcome=None
        if gap <= 0:
            continue
        if gap != 300 or not observed_range:
            outcome="INCOMPLETE_PATH"
        else:
            low,high=observed_range
            stop = low<=entry-atr if side=="BUY" else high>=entry+atr
            target = high>=entry+atr if side=="BUY" else low<=entry-atr
            outcome=("AMBIGUOUS" if stop and target else "STOP_FIRST" if stop else
                     "TARGET_FIRST" if target else "HORIZON" if age>=3600 else None)
        db.execute("""UPDATE v3_candidate_checks SET last_seen=?,path=? WHERE
            symbol=? AND profile=? AND model=? AND side=? AND bar=?""",
            (stamp,outcome,symbol,profile,model,side,origin))
    if review.get("paper_opened"):
        db.execute("""UPDATE v3_candidate_checks SET confirmed=? WHERE symbol=? AND profile=?
            AND model=? AND side=? AND bar>=? AND bar<? AND confirmed IS NULL""",
            (stamp,symbol,profile,evidence.get("setup"),review.get("side"),
             (bar-timedelta(minutes=15)).isoformat(),stamp))
    db.execute("DELETE FROM v3_candidate_checks WHERE bar<?",
               ((now-timedelta(days=7)).isoformat(),))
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
        atr=evidence.get("atr")
        if (failed and attempt.get("model_status") == "ACTIVE"
                and attempt.get("side") in ("BUY","SELL") and isinstance(atr,(int,float)) and isfinite(atr) and atr>0):
            missing=failed[0] if len(failed)==1 else "MULTI:"+",".join(sorted(failed))
            db.execute("""INSERT OR IGNORE INTO v3_candidate_checks
                VALUES(?,?,?,?,?,?,?,?,?,NULL,NULL)""",
                (symbol,profile,attempt["model"],attempt["side"],stamp,missing,price,atr,stamp))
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
    diagnostic=[]
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='v3_candidate_checks'").fetchone():
        agg=db.execute("""SELECT CASE WHEN missing LIKE 'MULTI:%' THEN 'MULTI' ELSE missing END,
            count(*),count(confirmed),sum(path='TARGET_FIRST'),sum(path='STOP_FIRST'),
            sum(path IN ('AMBIGUOUS','INCOMPLETE_PATH'))
            FROM v3_candidate_checks GROUP BY 1 ORDER BY 2 DESC LIMIT 12""")
        diagnostic=["Tekil sembol/model/yön/mum | referans ±1 ATR, 60 dk; varsayımsal, emir değil"]
        diagnostic += [f"{check}: {n} aday | 15 dk içinde açılan {confirmed} | hedef önce {tp or 0} | stop önce {sl or 0} | belirsiz/eksik {unknown or 0}"
                       for check,n,confirmed,tp,sl,unknown in agg]
    return diagnostic + [f"IZLE | {symbol} {side} | {model} | eksik={missing} | M5 UTC={bar}"
            for symbol, side, model, missing, bar in active] + [f"{reason} | izlenen={n} | 15 dk icinde paper acilan={opened} | "
            f"30 dk yonlu fiyat hareketi={move(m30)} (n={n30}) | "
            f"60 dk={move(m60)} (n={n60})"
            for reason, n, opened, n30, m30, n60, m60 in rows]
