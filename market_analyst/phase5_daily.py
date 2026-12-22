"""Daily PAPER evidence and non-overlapping forward cohorts."""
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, time, timedelta
import json
import logging
from math import ceil, isfinite
import os
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from . import v51
from .market_groups import group_for
from .paper_statistics import summarize
from .phase4_exit import ARMS
from .v4_validation import WINDOW_SIZE

LOG = logging.getLogger(__name__)
ISTANBUL = ZoneInfo("Europe/Istanbul")
FAMILIES = ("forex", "indices", "energy", "metals", "unknown")
STEP = timedelta(minutes=5)
FLAG = "PAPER_PHASE5_DAILY_ENABLED"
VERSION = "phase5_daily_v1"


def enabled():
    return os.getenv(FLAG, "").strip().lower() in {"1", "true"}


def _stamp(raw):
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return stamp if stamp.utcoffset() is not None else None


def _finite(value):
    return type(value) in (int, float) and isfinite(value)


def _exists(db, table):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def _in_day(stamp, start, cutoff):
    return stamp is not None and start <= stamp < cutoff


def _bounds(day):
    return (datetime.combine(day, time.min, ISTANBUL).astimezone(UTC),
            datetime.combine(day + timedelta(days=1), time.min, ISTANBUL).astimezone(UTC))


def review_windows(records, *, paired=False):
    """Records are (id, opened datetime, closed datetime, R, baseline R)."""
    ordered = sorted(records, key=lambda row: (row[2], row[0]))
    first = ordered[:WINDOW_SIZE]
    boundary = first[-1][2] if len(first) == WINDOW_SIZE else None
    independent = [row for row in ordered[WINDOW_SIZE:] if row[1] > boundary][:WINDOW_SIZE] if boundary else []

    def metrics(rows):
        result = summarize([r[3] for r in rows])
        result["trade_ids"] = [r[0] for r in rows]
        if paired:
            result["mean_delta_r"] = (sum(r[3] - r[4] for r in rows) / len(rows)) if rows else None
        return result

    a, b = metrics(first), metrics(independent)
    ready = len(first) == len(independent) == WINDOW_SIZE
    passed = ready and all((x["mean_delta_r"] if paired else x["mean_r"]) > 0 for x in (a, b))
    return dict(first=a, forward=b, forward_after=boundary.isoformat() if boundary else None,
                status=("REVIEW_ELIGIBLE" if passed else "CRITERIA_NOT_MET") if ready else "INSUFFICIENT_SAMPLE")


def _trades(db, trade_join=""):
    return [dict(row) for row in db.execute(f"""
        SELECT {"p.evidence AS pair_detail," if trade_join else ""} t.id,t.symbol,t.opened_at,t.closed_at,t.status,t.net_r,t.last_bar,
               t.observed_bars,t.measurement_since,
               (SELECT detail FROM v3_paper_events e WHERE e.trade_id=t.id AND e.event='CLOSED'
                ORDER BY e.id DESC LIMIT 1) AS exit_detail
        FROM v3_paper_trades t {trade_join}""")]


def _early_stop(trade, cutoff):
    """Classify only the full M5 price path observable after entry."""
    opened, closed = _stamp(trade["opened_at"]), _stamp(trade["closed_at"])
    first, last = _stamp(trade["measurement_since"]), _stamp(trade["last_bar"])
    if opened is None or first is None or last is None:
        return "unknown"
    expected = datetime.fromtimestamp(ceil(opened.timestamp() / 300) * 300, UTC)
    bars = (last - first) / STEP + 1
    if first != expected or bars < 1 or bars != trade["observed_bars"]:
        return "unknown"
    deadline = opened + timedelta(minutes=15)
    if closed is not None and closed <= cutoff:
        if trade["status"] != "CLOSED" or not _finite(trade["net_r"]) or not trade["exit_detail"]:
            return "unknown"
        reason = trade["exit_detail"].rsplit("exit=", 1)[-1]
        if reason in {"SL", "SL_AFTER_TP1"}:
            if closed <= deadline:
                return "stop"
            if last < deadline < closed:
                return "unknown"
        return "no_stop"
    if closed is not None and last < deadline < closed:
        return "unknown"
    return "no_stop" if deadline <= min(cutoff, last + STEP) else "unknown"


def _trade_day(trades, start, cutoff):
    opened = [t for t in trades if _in_day(_stamp(t["opened_at"]), start, cutoff)]
    closed_today = [t for t in trades if _in_day(_stamp(t["closed_at"]), start, cutoff)]
    resolved = sorted((t for t in closed_today if t["status"] == "CLOSED" and _finite(t["net_r"])),
                      key=lambda t: (_stamp(t["closed_at"]), t["id"]))
    stats = summarize([t["net_r"] for t in resolved])
    stop = Counter(_early_stop(t, cutoff) for t in opened)
    measured = stop["stop"] + stop["no_stop"]
    return dict(opened=len(opened), closed=stats["closed"], total_r=stats["total_r"], mean_r=stats["mean_r"],
                profit_factor=stats["profit_factor"], max_drawdown_r=stats["max_drawdown_r"],
                ambiguous=sum(t["status"] == "AMBIGUOUS" for t in closed_today),
                early_stop_m5=dict(stops=stop["stop"], measured=measured, unknown=stop["unknown"],
                                   rate=stop["stop"] / measured if measured else None))


def _spread_trial(extras, cutoff):
    """Only decisions saved at entry belong to this version. Never classify old fills."""
    groups = {"keep": [], "skip": []}
    opened = Counter()
    ambiguous = Counter()
    for t in extras:
        start, end = _stamp(t["opened_at"]), _stamp(t["closed_at"])
        if not start or start >= cutoff:
            continue
        try:
            trial = json.loads(t["pair_detail"])["shadow"]["evidence"]["spread_stop_v1"]
            decision = trial["keep"]
            if type(decision) is not bool:
                continue
        except (ValueError, KeyError, TypeError):
            continue
        key = "keep" if decision else "skip"
        opened[key] += 1
        if not end or not start <= end < cutoff:
            continue
        if t["status"] == "AMBIGUOUS":
            ambiguous[key] += 1
        elif t["status"] == "CLOSED" and _finite(t["net_r"]):
            groups[key].append((t["id"], start, end, t["net_r"], None))
    result = {"automatic_promotion": False, "validation": review_windows(groups["keep"])}
    for key, records in groups.items():
        total = sum(row[3] for row in records)
        result[key] = dict(opened=opened[key], closed=len(records), ambiguous=ambiguous[key],
                           total_r=total, mean_r=total/len(records) if records else None)
    return result


def _shadow(path, start, cutoff):
    from .phase3_entry import VERSION as phase3_version
    shadow = Path(path).with_name(phase3_version + ".sqlite3").resolve()
    if not shadow.exists():
        return None, [], 0, None
    with closing(sqlite3.connect(shadow.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        if not _exists(db, "phase3_pairs"):
            return None, [], 0, None
        pairs = db.execute("""SELECT family, baseline_open, shadow_state, evidence, candle_at, seen_at
            FROM phase3_pairs WHERE candle_at>=? AND candle_at<?""",
            ((start-STEP).isoformat(), (cutoff-STEP).isoformat())).fetchall()
        pairs = [p for p in pairs if _in_day(_stamp(p["seen_at"]), start, cutoff)]
        extras = _trades(db, "JOIN phase3_pairs p ON p.trade_id=t.id AND p.baseline_open=0")
        unknown = db.execute("""SELECT COUNT(*) FROM phase3_pairs
            WHERE trade_id IS NOT NULL AND baseline_open IS NULL AND seen_at>=? AND seen_at<?""",
            (start.isoformat(), cutoff.isoformat())).fetchone()[0]
        trial = v51.snapshot(db, cutoff)
    return pairs, extras, unknown, trial


def _candidates(pairs):
    if not pairs:
        return dict(coverage="NO_RECORDED_CANDIDATES", unique_candidates=None,
                    baseline_veto_candidates=None, baseline_vetoes=None, baseline_failed_checks=None,
                    shadow_veto_candidates=None, shadow_vetoes=None, shadow_outcomes=None)
    baseline_vetoes, shadow_vetoes, states, failed_checks = Counter(), Counter(), Counter(), Counter()
    baseline_count = shadow_count = 0
    for row in pairs:
        evidence = json.loads(row["evidence"])
        if row["baseline_open"] == 0:
            baseline = evidence.get("baseline", {})
            reasons = set(baseline.get("blockers") or ())
            baseline_vetoes.update(reasons)
            failed_checks.update(key for key, passed in (baseline.get("checks") or {}).items()
                                 if passed is False)
            baseline_count += bool(reasons)
        state = row["shadow_state"]
        states[state] += 1
        if state in {"VETO", "VETO_RETRY_DATA"}:
            shadow_count += 1
            shadow_vetoes[evidence["shadow"]["reason"]] += 1
    return dict(coverage="RECORDED_CANDIDATES", unique_candidates=len(pairs),
                baseline_veto_candidates=baseline_count, baseline_vetoes=dict(baseline_vetoes),
                baseline_failed_checks=dict(failed_checks),
                shadow_veto_candidates=shadow_count, shadow_vetoes=dict(shadow_vetoes),
                shadow_outcomes=dict(states))


def _exit_windows(db, cutoff):
    if not _exists(db, "phase4_exit_cohort"):
        return {}
    trials = {policy: [] for policy in ARMS}
    for row in db.execute("""SELECT a.policy,a.trade_id,a.opened_at,a.closed_at,a.net_r,b.closed_at,b.net_r
        FROM phase4_exit_cohort c JOIN v3_exit_trials a ON a.trade_id=c.trade_id
        JOIN v3_exit_trials b ON b.trade_id=c.trade_id AND b.policy='baseline'
        WHERE a.status='CLOSED' AND b.status='CLOSED' AND a.policy!='baseline'"""):
        policy, tid, opened, closed, outcome, base_closed, base_outcome = row
        opened, closed, base_closed = map(_stamp, (opened, closed, base_closed))
        if (policy in trials and opened and closed and base_closed
                and opened <= min(closed, base_closed) and max(closed, base_closed) < cutoff
                and _finite(outcome) and _finite(base_outcome)):
            trials[policy].append((tid, opened, max(closed, base_closed), outcome, base_outcome))
    return {policy: review_windows(rows, paired=True) for policy, rows in trials.items()}


def daily_report(db, path, day, now):
    start, end = _bounds(day)
    cutoff = min(end, now)
    db.row_factory = sqlite3.Row
    main = _trades(db)
    pairs, extras, unpaired_shadow, trial = _shadow(path, start, cutoff)
    closed_extras = []
    for trade in extras:
        opened, closed = _stamp(trade["opened_at"]), _stamp(trade["closed_at"])
        if (trade["status"] == "CLOSED" and _finite(trade["net_r"])
                and opened and closed and opened <= closed < cutoff):
            closed_extras.append((trade["id"], opened, closed, trade["net_r"], None))
    return dict(version=VERSION, day=day.isoformat(), as_of=cutoff.isoformat(),
                complete=now >= end, window_size=WINDOW_SIZE, automatic_promotion=False,
                candidates=_candidates(pairs), paper=_trade_day(main, start, cutoff),
                extra_shadow=_trade_day(extras, start, cutoff), shadow_baseline_unknown=unpaired_shadow,
                spread_stop_v1=_spread_trial(extras, cutoff), v51=trial,
                entry_validation=review_windows(closed_extras), exit_validation=_exit_windows(db, cutoff),
                families={family: dict(
                    candidates=_candidates([p for p in pairs or () if (p["family"] or "unknown") == family]),
                    paper=_trade_day([t for t in main if group_for(t["symbol"]) == family], start, cutoff),
                    extra_shadow=_trade_day([t for t in extras if group_for(t["symbol"]) == family], start, cutoff))
                    for family in FAMILIES})


def fund_periods(path, day):
    from . import v5_fund
    from .phase3_entry import VERSION
    shadow = Path(path).with_name(VERSION + ".sqlite3").resolve()
    if not shadow.exists() or not v5_fund.enabled():
        return {}
    with closing(sqlite3.connect(shadow.as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
        if not _exists(db,"v5_fund_v1"):
            return {}
        start,end=_bounds(day)
        result={"fund":v5_fund.summary(db,start,end)}
        if day.weekday()==4:
            result["fund_week"]=v5_fund.summary(db,start-timedelta(days=4),end)
        return result


def publish(path, now):
    """Archive ended Istanbul weekdays and publish one current-day startup preview."""
    today = now.astimezone(ISTANBUL).date()
    with closing(sqlite3.connect(path, timeout=5)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS phase5_daily_reports(
            day TEXT, kind TEXT, generated_at TEXT, payload TEXT NOT NULL, PRIMARY KEY(day,kind))""")
        last = db.execute("SELECT MAX(day) FROM phase5_daily_reports WHERE kind='FINAL'").fetchone()[0]
        previous = today - timedelta(days=1)
        while previous.weekday() >= 5:
            previous -= timedelta(days=1)
        earliest = max(today - timedelta(days=7), datetime.fromisoformat(last).date() + timedelta(days=1)) if last else previous
        days = [(earliest + timedelta(days=i), "FINAL") for i in range(max(0, (today-earliest).days))
                if (earliest + timedelta(days=i)).weekday() < 5]
        if today.weekday() < 5:
            days.append((today, "PREVIEW"))
        for day, kind in days:
            if db.execute("SELECT 1 FROM phase5_daily_reports WHERE day=? AND kind=?", (day.isoformat(), kind)).fetchone():
                continue
            report = daily_report(db, path, day, now)
            if kind=="FINAL":
                try:
                    report.update(fund_periods(path,day))
                except Exception:
                    LOG.exception("PAPER_V5_PERIOD_ERROR")
            detail = json.dumps(dict(report, kind=kind), allow_nan=False)
            with db:
                inserted = db.execute("INSERT OR IGNORE INTO phase5_daily_reports VALUES(?,?,?,?)",
                                      (day.isoformat(), kind, now.isoformat(), detail)).rowcount
            if inserted:
                trial = report.pop("v51", None)
                if trial:
                    LOG.info("PAPER_V51_DAILY | %s", json.dumps(
                        dict(day=day.isoformat(), kind=kind, **trial), allow_nan=False))
                validations = {key: report.pop(key) for key in ("entry_validation", "exit_validation")}
                LOG.info("PAPER_PHASE5_DAILY | %s", json.dumps(dict(report, kind=kind), allow_nan=False))
                LOG.info("PAPER_PHASE5_VALIDATION | %s", json.dumps(
                    dict(day=day.isoformat(), kind=kind, **validations), allow_nan=False))
