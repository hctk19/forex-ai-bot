"""Conservative forward M5 path audit, isolated from the Phase 3 control."""
from collections import Counter
from datetime import datetime, timedelta
import json
import logging
import os

LOG = logging.getLogger(__name__)
FLAG = "PAPER_PHASE3_PATH_AUDIT_ENABLED"
VERSION = "phase3_path_v1"
STEP = timedelta(minutes=5)


def enabled():
    return os.getenv(FLAG, "").strip().lower() in {"1", "true"}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS phase3_path_v1 (
        trade_id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'TRACKING',
        last_bar TEXT, decision_at TEXT, reason TEXT, net_r REAL, evidence TEXT)""")


def admit(db, trade_id):
    db.execute("INSERT OR IGNORE INTO phase3_path_v1(trade_id) VALUES(?)", (trade_id,))


def _step(trade, bar, partial):
    # Mirror the single-target control model, including constant entry half-spread.
    direction = 1 if trade["side"] == "BUY" else -1
    stop, target, entry = trade["original_stop"], trade["tp1"], trade["entry"]
    offset = -direction * trade["spread"] / 2
    high, low = bar.high + offset, bar.low + offset
    hit_stop = low <= stop if direction == 1 else high >= stop
    hit_target = high >= target if direction == 1 else low <= target
    if not (hit_stop or hit_target):
        return None, None
    if partial:
        # A high/low anywhere in the fill candle cannot establish post-fill order.
        return "ENTRY_BAR_TOUCH_UNORDERED", None
    if hit_stop and hit_target:
        return "SAME_BAR_TP_SL", None
    friction = trade["friction"]
    risk = abs(entry - stop) + friction
    if hit_stop:
        fill = (min if direction == 1 else max)(stop, bar.open + offset)
        return "SL", (direction * (fill - entry) - friction) / risk
    return "TP1", (direction * (target - entry) - friction) / risk


def observe(db, symbol, provider, bars, now):
    # Only the newest 96 candles passed series_health's OHLC and ordering checks.
    cursor = db.execute("""SELECT a.trade_id,a.last_bar,t.side,t.opened_at,t.entry,
            t.original_stop,t.tp1,t.friction,t.review_json FROM phase3_path_v1 a
            JOIN v3_paper_trades t ON t.id=a.trade_id
            WHERE t.symbol=? AND a.status='TRACKING'""", (symbol,))
    names = [column[0] for column in cursor.description]
    for row in cursor.fetchall():
        trade = dict(zip(names, row))
        opened = datetime.fromisoformat(trade["opened_at"])
        audit = json.loads(trade["review_json"])["entry_audit"]
        trade["spread"] = audit["cost_evidence"]["spread"]
        last = trade["last_bar"]
        expected = (datetime.fromisoformat(last) + STEP if last else
                    opened.replace(minute=opened.minute // 5 * 5, second=0, microsecond=0))
        for bar in bars[-96:]:
            if bar.timestamp < expected or bar.timestamp + STEP > now:
                continue
            if provider != audit["source"]:
                reason, outcome = "PRICE_SOURCE_CHANGED", None
            elif bar.timestamp != expected:
                reason, outcome = "MISSING_M5", None
            else:
                reason, outcome = _step(trade, bar, bar.timestamp < opened)
            if reason is None:
                last = bar.timestamp.isoformat()
                expected += STEP
                continue
            status = "AMBIGUOUS" if outcome is None else "CLOSED"
            detail = json.dumps(dict(version=VERSION, trade_id=trade["trade_id"], symbol=symbol,
                                     expected=expected.isoformat(), candle=bar.timestamp.isoformat(),
                                     observed_at=now.isoformat(), source=provider,
                                     mid_ohlc=[bar.open, bar.high, bar.low, bar.close],
                                     reason=reason, status=status, net_r=outcome), allow_nan=False)
            changed = db.execute("""UPDATE phase3_path_v1 SET status=?,last_bar=?,decision_at=?,
                reason=?,net_r=?,evidence=? WHERE trade_id=? AND status='TRACKING'""",
                (status, bar.timestamp.isoformat(), now.isoformat(), reason, outcome,
                 detail, trade["trade_id"])).rowcount
            if changed:
                LOG.info("PAPER_PHASE3_PATH | %s", detail)
            break
        else:
            if last != trade["last_bar"]:
                db.execute("""UPDATE phase3_path_v1 SET last_bar=?
                    WHERE trade_id=? AND status='TRACKING'""", (last, trade["trade_id"]))


def report(db):
    rows = db.execute("""SELECT a.status,a.reason,a.net_r,t.status,t.net_r
        FROM phase3_path_v1 a JOIN v3_paper_trades t ON t.id=a.trade_id""").fetchall()
    paired = [(r, base) for state, _, r, ref, base in rows
              if state == ref == "CLOSED" and r is not None and base is not None]
    return dict(version=VERSION, enrolled=len(rows),
                states=dict(Counter(row[0] for row in rows)),
                reasons=dict(Counter(row[1] for row in rows if row[1])),
                control_closed_audit_ambiguous=sum(row[3] == "CLOSED" and row[0] == "AMBIGUOUS"
                                                   for row in rows),
                control_ambiguous_audit_closed=sum(row[3] == "AMBIGUOUS" and row[0] == "CLOSED"
                                                   for row in rows),
                paired_closed=len(paired),
                paired_mean_delta_r=(sum(r - base for r, base in paired) / len(paired) if paired else None),
                promotion=False)


def run(db, action, *args):
    """Keep audit failures from changing the control decision or interrupting observation."""
    if not enabled():
        return
    try:
        db.execute("SAVEPOINT path_audit")
        try:
            result = action(db, *args)
        except Exception:
            db.execute("ROLLBACK TO path_audit")
            raise
        finally:
            db.execute("RELEASE path_audit")
        if action is report:
            LOG.info("PAPER_PHASE3_PATH_SUMMARY | %s", json.dumps(result, allow_nan=False))
        return result
    except Exception:
        LOG.exception("PAPER_PHASE3_PATH_ERROR | action=%s", action.__name__)
