"""Forward-only matched PAPER exit measurement on the main journal's entries."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from math import isfinite
import os

VERSION = "phase4_matched_v1"
FLAG = "PAPER_PHASE4_MATCHED_ENABLED"
ARMS = ("partial_1r", "breakeven_1r", "atr_trail", "stall_30m_tighten")
REVIEW_COUNT = 20


def enabled():
    return os.getenv(FLAG, "").strip().lower() in {"1", "true"}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS phase4_exit_cohort (
        trade_id INTEGER PRIMARY KEY, admitted_at TEXT NOT NULL, source TEXT,
        baseline_peak_net_r REAL, baseline_measured_bars INTEGER NOT NULL DEFAULT 0
    )""")


def admit(db, trade_id, now, audit):
    source = (audit.get("providers") or {}).get("5m")
    db.execute("INSERT OR IGNORE INTO phase4_exit_cohort(trade_id,admitted_at,source) VALUES(?,?,?)",
               (trade_id, now.isoformat(), source))


def path_issue(row, stamp, opened, seconds, candle_source):
    """Any unseen whole interval can contain a stop or target."""
    if not row["phase4_source"] or not candle_source:
        return "PHASE4_CANDLE_SOURCE_UNVERIFIED"
    if row["phase4_source"] != candle_source:
        return "PHASE4_CANDLE_SOURCE_CHANGED"
    step = timedelta(seconds=seconds)
    if row["last_bar"]:
        expected = datetime.fromisoformat(row["last_bar"]) + step
    else:
        since_epoch = opened.timestamp()
        next_boundary = (since_epoch // seconds) * seconds
        if next_boundary < since_epoch:
            next_boundary += seconds
        expected = datetime.fromtimestamp(next_boundary, opened.tzinfo)
    if stamp != expected:
        return "PHASE4_PRICE_PATH_GAP"
    return None


def observe_baseline_bar(db, trade_id, favorable_r):
    db.execute("""UPDATE phase4_exit_cohort SET
        baseline_peak_net_r=MAX(COALESCE(baseline_peak_net_r, 0), ?),
        baseline_measured_bars=baseline_measured_bars+1 WHERE trade_id=?""",
        (favorable_r, trade_id))


def _bucket(peak, bars):
    if not bars or peak is None:
        return "UNMEASURED_BEFORE_EXIT"
    if peak < .25:
        return "BELOW_025R"
    if peak < .5:
        return "025_TO_05R"
    if peak < 1:
        return "05_TO_1R"
    return "AT_LEAST_1R"


def _pair_state(base, trial):
    if not base or not trial:
        return "unavailable"
    if base[0] == "AMBIGUOUS" or trial[0] == "AMBIGUOUS":
        return "ambiguous"
    if base[0] != "CLOSED" or trial[0] != "CLOSED":
        return "pending"
    if any(type(row[1]) not in (int, float) or not isfinite(row[1]) for row in (base, trial)):
        return "unavailable"
    return "matched"


def _comparison(pairs):
    n = len(pairs)
    if not n:
        return dict(n=0, baseline_total_r=None, variant_total_r=None, mean_delta_r=None)
    base = sum(row[0] for row in pairs)
    variant = sum(row[1] for row in pairs)
    return dict(n=n, baseline_total_r=base, variant_total_r=variant,
                mean_delta_r=sum(b-a for a, b in pairs)/n)


def report(db):
    cohort = db.execute("""SELECT trade_id, baseline_peak_net_r, baseline_measured_bars
                           FROM phase4_exit_cohort ORDER BY trade_id""").fetchall()
    closed = defaultdict(dict)
    reasons = Counter()
    for trade_id, policy, status, net_r, reason in db.execute("""
        SELECT t.trade_id,t.policy,t.status,t.net_r,t.exit_reason FROM v3_exit_trials t
        JOIN phase4_exit_cohort c ON c.trade_id=t.trade_id
        WHERE t.policy IN ('baseline','partial_1r','breakeven_1r','atr_trail','stall_30m_tighten')
        """):
        closed[trade_id][policy] = (status, net_r)
        if status == "AMBIGUOUS":
            reasons[f"{policy}:{reason or 'UNKNOWN'}"] += 1
    arms = {}
    common = []
    for trade_id, _, _ in cohort:
        lanes = closed[trade_id]
        if all(_pair_state(lanes.get("baseline"), lanes.get(arm)) == "matched" for arm in ARMS):
            common.append(trade_id)
    for arm in ARMS:
        counts = Counter()
        pairs = []
        buckets = defaultdict(list)
        for trade_id, peak, bars in cohort:
            base = closed[trade_id].get("baseline")
            trial = closed[trade_id].get(arm)
            state = _pair_state(base, trial)
            counts[state] += 1
            if state != "matched":
                continue
            pair = (base[1], trial[1])
            pairs.append(pair)
            if base[1] < -.01:
                buckets[_bucket(peak, bars)].append(pair)
        arms[arm] = dict(
            pairwise=_comparison(pairs), pending=counts["pending"], ambiguous=counts["ambiguous"],
            unavailable=counts["unavailable"],
            same_all_arms=_comparison([(closed[i]["baseline"][1], closed[i][arm][1]) for i in common]),
            baseline_loss_segments={k: _comparison(v) for k, v in sorted(buckets.items())},
            evidence="INSUFFICIENT_SAMPLE" if len(pairs) < REVIEW_COUNT else "REVIEW_ONLY",
        )
    return dict(version=VERSION, registered=len(cohort), common_closed=len(common),
                first_review_n=REVIEW_COUNT, automatic_promotion=False,
                baseline_path="NET_MFE_FULL_PRE_TERMINAL_M5_ONLY",
                excluded_ambiguity=dict(reasons), arms=arms)
