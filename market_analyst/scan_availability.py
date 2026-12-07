"""Rolling coverage from sampled broker-open scans. Never interpolate across downtime."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta
import sqlite3


def cached_status(provider, symbol, now):
    ig = getattr(provider, "ig", None) or provider
    quotes = getattr(getattr(ig, "_paper_quote_cache", None), "quotes", {})
    quote = quotes.get(symbol, {})
    try:
        age = (now - datetime.fromisoformat(quote["received_at"])).total_seconds()
    except (KeyError, ValueError, TypeError):
        return "UNKNOWN"
    return quote.get("market_status", "UNKNOWN") if 0 <= age <= 120 else "UNKNOWN"


def record(path, rows, now):
    since = int((now - timedelta(hours=24)).timestamp())
    stamp = int(now.timestamp())
    from .quiet_hours import quiet_seconds
    if quiet_seconds(now):
        return {}
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS scan_availability (
            stamp INTEGER, symbol TEXT, sample TEXT, PRIMARY KEY(stamp,symbol))""")
        db.executemany("INSERT OR REPLACE INTO scan_availability VALUES(?,?,?)",
                       [(stamp, symbol, sample) for symbol, sample in rows])
        db.execute("DELETE FROM scan_availability WHERE stamp<=?", (since,))
        history = db.execute("SELECT stamp,symbol,sample FROM scan_availability ORDER BY stamp")
        stats = defaultdict(lambda: dict(open_scans=0, missed=0, unknown=0, broker_closed=0, recoveries=0, last_recovery_seconds=None, longest_observed_gap_seconds=0))
        runs = {}
        for ts, symbol, sample in history:
            row = stats[symbol]
            if sample in {"READY", "MISSED"}:
                row["open_scans"] += 1
            if sample == "UNKNOWN":
                row["unknown"] += 1
            if sample == "CLOSED":
                row["broker_closed"] += 1
            previous_run = runs.get(symbol)
            if sample != "MISSED":
                if sample == "READY" and previous_run and ts-previous_run[1] <= 600:
                    row["recoveries"] += 1
                    row["last_recovery_seconds"] = ts-previous_run[0]
                runs.pop(symbol, None)
                continue
            row["missed"] += 1
            start, previous = runs.get(symbol, (ts, ts))
            if ts - previous > 600:
                start = ts
            runs[symbol] = start, ts
            row["longest_observed_gap_seconds"] = max(row["longest_observed_gap_seconds"], ts-start)
    return dict(stats)
