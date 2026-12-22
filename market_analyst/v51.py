"""Forward-only V5.1 PAPER evaluation. Never submits or changes a trade."""
from collections import Counter
from datetime import datetime
import json
import logging
import math
import os

from . import phase3_path, v51_risk, v51_stats, v51_reference

LOG = logging.getLogger(__name__)
VERSION = "v51_paper"


def enabled():
    return phase3_path.enabled() and os.getenv("PAPER_V51_ENABLED", "true").lower() in {"true", "1"}


def initialize(db):
    if enabled():
        db.execute("""CREATE TABLE IF NOT EXISTS v51_paper (
            trade_id INTEGER PRIMARY KEY, spread_ok INTEGER NOT NULL,
            risk_status TEXT NOT NULL, payload TEXT NOT NULL)""")


def admit(db, tid, trade, spread, quote_at=None):
    if not enabled():
        return
    # The action is called inside phase3_path.run's savepoint. No retroactive enrollment.
    if not db.execute("SELECT 1 FROM phase3_path_v1 WHERE trade_id=?", (tid,)).fetchone():
        return
    ratio, limit = spread["ratio"], spread["limit"]
    if not (math.isfinite(ratio) and math.isfinite(limit) and 0 < limit <= .15):
        raise ValueError("Invalid V5.1 spread evidence")
    ok = 0 <= ratio <= limit
    risk = v51_risk.assess(trade.symbol, trade.side, trade.entry, trade.stop, trade.target,
                           trade.estimated_slippage, trade.equity)
    if quote_at:
        risk = v51_reference.supplement(db, trade, risk, quote_at)
    payload = json.dumps(dict(version=VERSION, trade_id=tid, symbol=trade.symbol,
                              entry=trade.entry, stop=trade.stop, target=trade.target,
                              side=trade.side, spread_ratio=ratio, spread_limit=limit,
                              spread_ok=ok, risk=risk, eligible=ok and risk["status"]=="PASS"),
                         allow_nan=False)
    changed = db.execute("INSERT OR IGNORE INTO v51_paper VALUES(?,?,?,?)",
                         (tid, int(ok), risk["status"], payload)).rowcount
    if changed:
        LOG.info("PAPER_V51_ENTRY | %s", payload)


def report(db, cutoff):
    if not enabled() or not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v51_paper'").fetchone():
        return None
    groups = {name: [] for name in ("control", "spread", "eligible", "extra")}
    counts = Counter()
    risk_counts = Counter()
    missing = Counter()
    rows = db.execute("""SELECT v.trade_id, t.symbol, t.opened_at, v.spread_ok, v.risk_status,
            a.status, a.decision_at, a.net_r, p.baseline_open, v.payload
        FROM v51_paper v JOIN v3_paper_trades t ON t.id=v.trade_id
        JOIN phase3_path_v1 a ON a.trade_id=t.id JOIN phase3_pairs p ON p.trade_id=t.id""")
    for tid, symbol, raw, spread, risk, state, decision, result, base, payload in rows:
        opened = datetime.fromisoformat(raw)
        if opened >= cutoff:
            continue
        counts["enrolled"] += 1
        risk_counts[risk] += 1
        if risk == "UNKNOWN":
            missing[symbol] += 1
            scenario = json.loads(payload)["risk"].get("scenario", {})
            if "stop_usd" in scenario:
                counts["public_usd_estimates"] += 1
        selected = bool(spread and risk == "PASS")
        counts["spread_ok"] += int(spread)
        counts["eligible"] += int(selected)
        end = datetime.fromisoformat(decision) if decision else None
        if not end or end >= cutoff:
            counts["pending"] += 1
            continue
        if (state != "CLOSED" or end < opened or not isinstance(result, (int, float))
                or not math.isfinite(result)):
            counts["unresolved"] += 1
            counts["eligible_unresolved"] += int(selected)
            continue
        row = (tid, opened, end, result)
        groups["control"].append(row)
        if spread:
            groups["spread"].append(row)
        if selected:
            groups["eligible"].append(row)
            if base == 0:
                groups["extra"].append(row)
    return dict(version=VERSION, counts=dict(counts), risk=dict(risk_counts),
                missing_symbols=dict(missing), automatic_promotion=False,
                **{key: v51_stats.summarize(records) for key, records in groups.items()})


def snapshot(db, cutoff, *, emit=False):
    try:
        data = report(db, cutoff)
        if data and emit:
            LOG.info("PAPER_V51_SCAN | %s", json.dumps(data, allow_nan=False))
        return data
    except Exception:
        LOG.exception("PAPER_V51_REPORT_ERROR")
        return None
