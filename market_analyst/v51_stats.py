"""Forward-only V5.1 PAPER statistics. No strategy promotion or order routing."""
from datetime import UTC, datetime
from math import isfinite, sqrt

from .paper_statistics import summarize as paper_metrics

REVIEW = 20
HOLDOUT = 100
GOAL_PCT = 70


def _wilson(wins, n):
    """Nominal 95% binomial interval. Correlated trades may reduce effective n."""
    if not n:
        return [None, None]
    z = 1.959963984540054
    p = wins / n
    center = p + z*z / (2*n)
    margin = z * sqrt((p*(1-p) + z*z/(4*n)) / n)
    denom = 1 + z*z/n
    return [0.0 if wins == 0 else 100 * (center - margin) / denom,
            100.0 if wins == n else 100 * (center + margin) / denom]


def _metrics(rows):
    result = paper_metrics([r[3] for r in rows])
    # Preserve the old denominator explicitly. V5 measures wins per certain
    # close, so breakevens cannot artificially inflate the observed goal.
    n = len(rows)
    result.update(n=n, decisive_win_rate_pct=result["win_rate_pct"],
                  win_rate_pct=100 * result["wins"] / n if n else None,
                  wilson_95_pct=_wilson(result["wins"], n))
    return {key: None if isinstance(v, float) and not isfinite(v) else v
            for key, v in result.items()}


def _window(rows, size):
    return dict(_metrics(rows), required=size, insufficient_sample=len(rows) < size,
                last_close=rows[-1][2].isoformat() if rows else None)


def _after(rows, previous, size):
    if len(previous) < REVIEW:
        return []
    cutoff = previous[-1][2]
    return [r for r in rows if r[1] > cutoff][:size]


def summarize(records):
    """Pass only certain closures of one frozen policy, as (id, open, close, net_r).

    Sort by actual closure, then trade ID. Later windows exclude trades already
    open at the preceding boundary. Their R remains in the overall statistics.
    """
    by_id, conflicts = {}, set()
    invalid = duplicates = 0
    for row in records:
        try:
            key, opened, closed, value = row
            if (type(key) not in (int, str) or key == ""
                    or not all(isinstance(dt, datetime) and dt.utcoffset() is not None
                               for dt in (opened, closed))
                    or type(value) not in (int, float) or not isfinite(value)):
                invalid += 1
                continue
            start, end = opened.astimezone(UTC), closed.astimezone(UTC)
            if end < start:
                invalid += 1
                continue
            clean = key, start, end, float(value)
        except (TypeError, ValueError, OverflowError):
            invalid += 1
            continue
        if key in by_id:
            duplicates += 1
            if clean != by_id[key]:
                conflicts.add(key)
        else:
            by_id[key] = clean
    rows = sorted((r for k, r in by_id.items() if k not in conflicts),
                  key=lambda r: (r[2], type(r[0]).__name__, r[0]))
    first = rows[:REVIEW]
    forward = _after(rows, first, REVIEW)
    independent = _after(rows, forward, HOLDOUT)
    test = _window(independent, HOLDOUT)
    ready = not test["insufficient_sample"]
    return dict(_metrics(rows), version="v51_stats_v1",
                invalid_results=invalid, duplicate_rows=duplicates, conflicting_ids=len(conflicts),
                first=_window(first, REVIEW), forward=_window(forward, REVIEW),
                independent=test, insufficient_sample=not ready, goal_pct=GOAL_PCT,
                observed_goal_met=test["win_rate_pct"] > GOAL_PCT if ready else None,
                automatic_promotion=False, profitability_verified=False)
