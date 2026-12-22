"""V5.2 retest research and V5.3 profile windows. Isolated from order routing."""
from collections import Counter
from datetime import datetime, timedelta
import json
import logging
import os

from . import phase3_entry as control, phase3_path, v51_risk, v51_stats, v51_reference, v53_setup
from .family_strategies import _validated, atr, efficiency, trend, weekly_pause, opening_range_window
from .instrument_profiles import get_profile
from .models import Timeframe
from .quiet_hours import quiet_seconds
from .structure_entry import PARAMETERS

LOG = logging.getLogger(__name__)
STEP = timedelta(minutes=5)
WATCH = "v52_retest_v1"
PROFILE = "v53_window_v1"
SETUP = "v53_setup_v2"


def enabled(lane):
    if lane == SETUP:
        return enabled(PROFILE) and os.getenv("PAPER_V53_SETUP_ENABLED","true").lower() in {"1","true"}
    key = "PAPER_V52_ENABLED" if lane == WATCH else "PAPER_V53_ENABLED"
    return os.getenv(key, "true").lower() in {"true", "1"}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v5_last (
        symbol TEXT PRIMARY KEY, candidate TEXT, retry TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS v52_watch (
        symbol TEXT PRIMARY KEY, origin TEXT, data TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS v5_forward (
        id INTEGER PRIMARY KEY, lane TEXT, candidate TEXT, symbol TEXT, regime TEXT,
        opened TEXT, source TEXT, payload TEXT, next_bar TEXT, status TEXT,
        closed TEXT, net_r REAL, reason TEXT, base_open INTEGER, phase3_state TEXT, UNIQUE(lane,candidate))""")
    db.execute("CREATE INDEX IF NOT EXISTS v5_key ON v5_forward(candidate)")
    db.execute("CREATE INDEX IF NOT EXISTS v5_pending ON v5_forward(symbol,status)")


def window(profile):
    # Change just one context window. Trigger, execution, stop and target stay fixed.
    return {"forex": ("ema_period", profile.pullback_lookback),
            "energy": ("energy_range_bars", profile.breakout_lookback),
            "metals": ("metals_range_bars", profile.breakout_lookback),
            "indices": ("breakout_bars", profile.pullback_lookback)}[profile.group]


def regime(histories, profile):
    bars, hourly = histories[Timeframe.M5], histories[Timeframe.H1]
    vol, prior = atr(bars), atr(bars[:-14])
    strength, direction = efficiency(hourly), trend(hourly)
    ratio = vol / prior if prior > 0 else None
    if ratio is None or vol <= 0:
        label = "UNKNOWN"
    elif ratio >= 2:
        label = "HIGH_VOLATILITY"
    elif ratio <= .5:
        label = "COMPRESSION"
    elif direction and strength >= profile.minimum_efficiency:
        label = "UP" if direction == 1 else "DOWN"
    elif strength < profile.minimum_efficiency:
        label = "RANGE"
    else:
        label = "MIXED"
    return dict(label=label, h1_efficiency=strength, direction=direction,
                threshold=profile.minimum_efficiency, atr_ratio=ratio)


def advance(watch, bars, now, source):
    """Never infer a fill from a historical touch or replay an earlier trigger."""
    first = datetime.fromisoformat(watch["signal"])
    armed = datetime.fromisoformat(watch["armed"])
    if source != watch["source"]:
        return "SOURCE_CHANGED"
    if now >= first + 8 * STEP:
        return "EXPIRED"
    end = bars[-1].timestamp
    if end <= first:
        return "WAIT"
    side = 1 if watch["side"] == "BUY" else -1
    expected = first + STEP
    for bar in bars:
        if bar.timestamp <= first:
            continue
        if bar.timestamp != expected or bar.timestamp + STEP > now:
            return "DATA_GAP"
        expected += STEP
        low, high = (bar.low, bar.high) if side == 1 else (bar.high, bar.low)
        if side*(low-watch["stop"]) <= 0 or side*(high-watch["target"]) >= 0:
            return "INVALIDATED"
        if bar.timestamp < armed:
            continue
        if side*(low-watch["level"]) <= 0:
            if side*(bar.close-watch["level"]) <= 0:
                return "LEVEL_LOST"
            return "RETEST" if bar.timestamp == end else "MISSED_RETEST"
    return "WAIT"


def observe(db, symbol, source, bars, now):
    rows = db.execute("""SELECT id,lane,opened,source,payload,next_bar FROM v5_forward
                         WHERE status='TRACKING' AND symbol=?""", (symbol,)).fetchall()
    for tid, lane, opened, original, payload, stamp in rows:
        trade = json.loads(payload)
        expected = datetime.fromisoformat(stamp)
        for bar in bars[-96:]:
            if bar.timestamp < expected or bar.timestamp + STEP > now:
                continue
            if original != source or bar.timestamp != expected:
                reason, result = "SOURCE_CHANGED" if original != source else "DATA_GAP", None
            else:
                reason, result = phase3_path._step(trade, bar, bar.timestamp < datetime.fromisoformat(opened))
            if reason is None:
                expected += STEP
                continue
            state = "CLOSED" if result is not None else "AMBIGUOUS"
            db.execute("UPDATE v5_forward SET status=?,closed=?,net_r=?,reason=? WHERE id=?",
                       (state, now.isoformat(), result, reason, tid))
            LOG.info("PAPER_V5_EXIT | %s", json.dumps(dict(id=tid, lane=lane, symbol=symbol,
                     status=state, reason=reason, net_r=result, bar=bar.timestamp.isoformat())))
            break
        else:
            if expected.isoformat() != stamp:
                db.execute("UPDATE v5_forward SET next_bar=? WHERE id=?", (expected.isoformat(), tid))


def simulate(db, lane, key, proposal, symbol, regime_name, source, quote, now):
    if proposal["state"] != "TRIGGERED":
        return proposal["reason"]
    result, trade = control.execute(proposal, symbol, quote)
    if not trade:
        return result["reason"]
    risk = v51_risk.assess(symbol, trade.side, trade.entry, trade.stop, trade.target,
                           trade.estimated_slippage, trade.equity)
    risk = v51_reference.supplement(db, trade, risk, quote["quote_at"])
    spread = result["evidence"]["spread_stop_v1"]
    payload = dict(atr=proposal.get('atr'), side=trade.side, entry=trade.entry, original_stop=trade.stop, tp1=trade.target,
                   friction=trade.estimated_slippage, spread=quote["spread"], quote_at=quote["quote_at"],
                   bid=quote["bid"], ask=quote["ask"], risk=risk, spread_ok=spread["keep"],
                   eligible=spread["keep"] and risk["status"]=="PASS", evidence=result["evidence"])
    stamp = now.replace(minute=now.minute//5*5, second=0, microsecond=0)
    cursor = db.execute("""INSERT OR IGNORE INTO v5_forward
        (lane,candidate,symbol,regime,opened,source,payload,next_bar,status)
        VALUES(?,?,?,?,?,?,?,?,'TRACKING')""", (lane, key, symbol, regime_name, now.isoformat(),
        source, json.dumps(payload, allow_nan=False), stamp.isoformat()))
    if cursor.rowcount:
        LOG.info("PAPER_V5_ENTRY | %s", json.dumps(dict(id=cursor.lastrowid, lane=lane, candidate=key,
                 regime=regime_name, symbol=symbol, **payload), allow_nan=False))
    return "RESEARCH_OPEN" if cursor.rowcount else "ALREADY_RECORDED"

def evaluate(db, key, snapshot, provider, now, base, shadow, quote):
    if not (enabled(WATCH) or enabled(PROFILE)):
        return
    symbol = snapshot.symbol
    last = db.execute("SELECT retry FROM v5_last WHERE symbol=? AND candidate=?", (symbol,key)).fetchone()
    retry = json.loads(last[0]) if last else None
    if last and not retry:
        return
    histories, error = _validated(snapshot, now)
    if error or weekly_pause(now) or quiet_seconds(now):
        return
    profile = get_profile(symbol)
    bars = histories[Timeframe.M5]
    bar = bars[-1]
    source = snapshot.series[Timeframe.M5].provider
    if not bar.timestamp + STEP <= now < bar.timestamp + 2*STEP:
        return
    context = regime(histories, profile)
    current = context["label"]
    decisions = {}
    if enabled(WATCH) and (retry is None or "watch" in retry):
        prior = db.execute("SELECT origin,data FROM v52_watch WHERE symbol=?", (symbol,)).fetchone()
        if prior:
            origin, raw = prior
            watch = json.loads(raw)
            state = advance(watch, bars, now, source)
            if state == "RETEST":
                if profile.group == "indices" and not opening_range_window(symbol, now)["active"]:
                    state = "SESSION_ENDED"
                elif profile.group == "forex" and trend(histories[Timeframe.H1]) != (
                        1 if watch["side"] == "BUY" else -1):
                    state = "TREND_CHANGED"
                else:
                    draft = dict(state="TRIGGERED", side=watch["side"], stop=watch["stop"],
                                 target=watch["target"], ready_at=bar.timestamp+STEP,
                                 atr=atr(bars), evidence=dict(origin=origin, level=watch["level"],
                                 stop_invalidation=control.INVALIDATION[profile.group]))
                    if not quote:
                        quote = control.observed_quote(provider, snapshot, now)
                    state = simulate(db, WATCH, key, draft, symbol, current, source, quote, now)
            decisions["watch"] = state
            decisions["origin"] = origin
            if state not in ("WAIT", "FRESH_POST_CLOSE_IG_QUOTE_REQUIRED"):
                db.execute("DELETE FROM v52_watch WHERE symbol=?", (symbol,))
        ev = shadow.get("evidence", {})
        execution = ev.get("execution")
        if (shadow["reason"] in {"REWARD_RISK_FAILED_AT_QUOTE", "MAXIMUM_STOP_RISK_EXCEEDED"}
                and execution and ev.get("level") is not None):
            buy = execution["fill"] > execution["stop"]
            sign = 1 if buy else -1
            if (sign*(execution["fill"]-bar.close) > 0
                    and sign*(execution["target"]-execution["fill"]) > 0):
                watch = dict(signal=bar.timestamp.isoformat(), armed=now.isoformat(), source=source,
                             level=ev["level"], stop=execution["stop"], target=execution["target"],
                             side="BUY" if buy else "SELL")
                added = db.execute("INSERT OR IGNORE INTO v52_watch VALUES(?,?,?)",
                                   (symbol,key,json.dumps(watch))).rowcount
                decisions["armed"] = bool(added)
    if enabled(PROFILE) and (retry is None or "profile" in retry):
        name, length = window(profile)
        variant = control.plan(snapshot, now, context_parameters={**PARAMETERS, name:length})
        if variant["state"] == "TRIGGERED" and not quote:
            quote = control.observed_quote(provider, snapshot, now)
        decisions["profile"] = simulate(db, PROFILE, key, variant, symbol, current, source, quote, now)
        decisions["window"] = {name:length}
    if (enabled(SETUP) and Timeframe.M15 in histories
            and (retry is None or "setup" in retry)):
        variant = v53_setup.plan(profile, histories, now)
        if variant["state"] == "TRIGGERED" and not quote:
            quote = control.observed_quote(provider, snapshot, now)
        decisions["setup"] = simulate(db, SETUP, key, variant, symbol, current, source, quote, now)
        decisions["rule"] = v53_setup.rule(profile)
        decisions["setup_evidence"] = variant["evidence"]
    pending = [name for name in ("watch","profile","setup")
               if decisions.get(name) == "FRESH_POST_CLOSE_IG_QUOTE_REQUIRED"]
    if shadow.get("state") == "WAIT_QUOTE":
        pending.append("watch")
    db.execute("INSERT OR REPLACE INTO v5_last VALUES(?,?,?)", (symbol,key,json.dumps(pending)))
    LOG.info("PAPER_V5_PAIR | %s", json.dumps(dict(candidate=key, symbol=symbol, regime=context,
             baseline_open=base, control=shadow["reason"], **decisions), allow_nan=False))


def sync(db, key, base, state):
    db.execute("UPDATE v5_forward SET base_open=?,phase3_state=? WHERE candidate=?",
               (base, state, key))


def report(db):
    result = dict(automatic_promotion=False,
                  watching=db.execute("SELECT COUNT(*) FROM v52_watch").fetchone()[0])
    for lane in (WATCH, PROFILE, SETUP):
        counts, closed, extra, qualified = Counter(), [], [], []
        rows = db.execute("""SELECT t.id,t.opened,t.closed,t.net_r,t.status,t.payload,
            t.base_open,t.phase3_state,t.regime,t.symbol FROM v5_forward t WHERE t.lane=?""", (lane,))
        regimes, symbols = {}, {}
        for tid, opened, end, value, state, payload, base, shadow, label, symbol in rows:
            counts[state] += 1
            info = json.loads(payload)
            counts["risk_"+info["risk"]["status"]] += 1
            if "stop_usd" in info["risk"].get("scenario", {}):
                counts["public_usd_estimates"] += 1
            if state != "CLOSED":
                continue
            row = (tid, datetime.fromisoformat(opened), datetime.fromisoformat(end), value)
            closed.append(row)
            if base == 0:
                extra.append(row)
            if info["eligible"]:
                qualified.append(row)
            if shadow and shadow != "SHADOW_OPEN":
                counts["closed_without_phase3_fill"] += 1
            for table, name in ((regimes,label), (symbols,symbol)):
                bucket = table.setdefault(name, dict(n=0, total_r=0))
                bucket["n"] += 1
                bucket["total_r"] += value

        def compact(records):
            stats = v51_stats.summarize(records)
            return {k:stats[k] for k in ("n","wins","mean_r","total_r","profit_factor",
                                         "insufficient_sample","observed_goal_met")}

        result[lane] = dict(counts=dict(counts), all=compact(closed), extra=compact(extra),
                            qualified=compact(qualified), regimes=regimes, symbols=symbols)
    LOG.info("PAPER_V5_FORWARD | %s", json.dumps(result, allow_nan=False))
    return result
