"""One structural context and one closed M5 trigger per family, for PAPER research."""
import os
from datetime import datetime, timedelta
from math import isfinite

from .agents.core import Candidate
from .agents.risk_manager import evaluate as evaluate_risk
from .family_strategies import (_validated, atr, efficiency, ema, opening_range,
                               opening_range_window, opposing_targets, trend, weekly_pause)
from .instrument_profiles import get_profile
from .market_groups import group_policy
from .models import Timeframe
from .paper_costs import normalize_quote
from .paper_learning import micro_lot
from .quiet_hours import quiet_seconds
from .structure_entry import PARAMETERS, PLAYBOOKS

VERSION = "phase3_simple_v1"
FLAG = "PAPER_PHASE3_SHADOW_ENABLED"
INVALIDATION = {
    "forex": "Breaking the pullback candle extreme invalidates the reclaimed trend level.",
    "metals": "Breaking the sweep extreme invalidates the return inside the prior range.",
    "energy": "Trading beyond the retest extreme back inside the prior range invalidates the breakout.",
    "indices": "Trading beyond the retest extreme inside the opening range invalidates the breakout.",
}


def enabled():
    return os.getenv(FLAG, "").strip().lower() in {"1", "true"}


def wait(reason, evidence, *, state="VETO", **values):
    return dict(state=state, reason=reason, evidence=evidence, **values)


def _breakout_context(bars, opening, *, parameters=PARAMETERS):
    start = (datetime.fromisoformat(opening["session_start"]) + timedelta(minutes=30)
             if opening is not None else None)
    for back in range(1, parameters["breakout_bars"] + 1):
        index = len(bars) - 1 - back
        previous, breakout = bars[index - 1:index + 1]
        if start is not None and breakout.timestamp < start:
            break
        before = bars[index - parameters["energy_range_bars"]:index]
        high = opening["high"] if opening is not None else max(bar.high for bar in before)
        low = opening["low"] if opening is not None else min(bar.low for bar in before)
        for side, level in ((1, high), (-1, low)):
            if side * (previous.close - level) <= 0 < side * (breakout.close - level):
                return side, level, breakout.timestamp.isoformat()
    return 0, None, None


def _context(profile, histories, now, *, parameters=PARAMETERS):
    m5, m15, h1 = (histories[tf] for tf in (Timeframe.M5, Timeframe.M15, Timeframe.H1))
    bar = m5[-1]
    group = profile.group
    if group == "forex":
        # The level and directional context must already exist when the trigger bar opens.
        prior_m15 = [b.close for b in m15 if b.timestamp + timedelta(minutes=15) <= bar.timestamp]
        prior_h1 = [b for b in h1 if b.timestamp + timedelta(hours=1) <= bar.timestamp]
        return trend(prior_h1), ema(prior_m15, parameters.get("ema_period", 8)), None
    if group == "metals":
        prior = [b for b in m15 if b.timestamp + timedelta(minutes=15) <= bar.timestamp]
        low = min(b.low for b in prior[-parameters["metals_range_bars"]:])
        high = max(b.high for b in prior[-parameters["metals_range_bars"]:])
        if bar.low < low < bar.close < high and bar.high <= high:
            return 1, low, None
        if bar.high > high > bar.close > low and bar.low >= low:
            return -1, high, None
        return 0, None, None
    opening = None
    if group == "indices":
        window = opening_range_window(profile.symbol, now)
        if not window["active"]:
            return 0, None, window["status"]
        opening = opening_range(profile.symbol, m5, now)
        if opening is None:
            return 0, None, "OPENING_RANGE_CANDLES_MISSING"
    return _breakout_context(m5, opening, parameters=parameters)


def plan(snapshot, now, *, context_parameters=None):
    histories, error = _validated(snapshot, now)
    if error:
        return wait(error, {})
    profile = get_profile(snapshot.symbol)
    if quiet_seconds(now) or weekly_pause(now):
        return wait("MARKET_SCHEDULE_CLOSED", {})
    m5, m15, h1 = (histories[tf] for tf in (Timeframe.M5, Timeframe.M15, Timeframe.H1))
    bar = m5[-1]
    vol = atr(m5)
    if not isfinite(vol) or vol <= 0:
        return wait("INVALID_STOP_VOLATILITY", {})
    side, level, context_at = (_context(profile, histories, now) if context_parameters is None else
                                   _context(profile, histories, now, parameters=context_parameters))
    body = abs(bar.close - bar.open) / (bar.high - bar.low or 1)
    h1_eff = efficiency(h1)
    m15_side = trend(m15)
    reversal = profile.group == "metals"
    efficiency_threshold = profile.maximum_reversal_efficiency if reversal else profile.minimum_efficiency
    efficiency_pass = h1_eff <= efficiency_threshold if reversal else h1_eff >= efficiency_threshold
    checks = {
        "m5_body": {"value": body, "threshold": profile.minimum_body, "pass": body >= profile.minimum_body},
        "h1_efficiency": {"value": h1_eff, "threshold": efficiency_threshold,
                          "comparison": "<=" if reversal else ">=", "pass": efficiency_pass},
        "m15_alignment": {"value": m15_side, "threshold": side, "pass": bool(side and m15_side == side)},
        "h1_direction": {"value": trend(h1), "threshold": side, "pass": bool(side and trend(h1) == side)},
    }
    relative_level = (side * ((bar.low if side == 1 else bar.high) - level)
                      if level is not None else None)
    threshold = 0 if profile.group == "metals" else PARAMETERS["touch_atr"] * vol
    close_offset = side * (bar.close - level) if level is not None else None
    previous = m5[-2]
    previous_touch = (level is not None and str(context_at) != previous.timestamp.isoformat()
                      and side * ((previous.low if side == 1 else previous.high) - level) <= threshold
                      and side * (previous.close - level) > 0)
    # Consecutive qualifying touches belong to the same retest. A new excursion
    # and retest after a rejected quote can produce a fresh trigger.
    triggered = bool(side and relative_level <= threshold and close_offset > 0
                     and (profile.group == "metals" or not previous_touch))
    evidence = dict(setup=PLAYBOOKS[profile.group], level=level, context_at=context_at,
                    trigger=dict(touch_offset=relative_level, touch_threshold=threshold,
                                 close_offset=close_offset, close_threshold=0,
                                 previous_touch=previous_touch, passed=triggered),
                    quality=checks, quality_score=sum(c["pass"] for c in checks.values()),
                    signal_at=bar.timestamp.isoformat(), stop_invalidation=INVALIDATION[profile.group])
    if not triggered:
        missing = context_at == "OPENING_RANGE_CANDLES_MISSING"
        return wait(str(context_at) if missing else "WAIT_FOR_CONTEXT_OR_CLOSED_RETEST",
                    evidence, state="VETO" if missing else "NO_TRIGGER")
    return finish(histories, profile, side, level, vol, evidence)


def finish(histories, profile, side, level, vol, evidence, *, reason="CLOSED_RETEST"):
    bar = histories[Timeframe.M5][-1]
    stop = ((min(bar.low, level) if side == 1 else max(bar.high, level))
            - side * profile.stop_buffer * vol)
    if stop <= 0 or side * (bar.close - stop) <= 0:
        return wait("INVALID_STRUCTURAL_STOP", evidence)
    targets = opposing_targets(histories, side, bar.close)
    if not targets:
        return wait("NO_STRUCTURAL_REWARD", evidence)
    return dict(state="TRIGGERED", reason=reason, evidence=evidence,
                side="BUY" if side == 1 else "SELL", stop=stop, target=targets[0],
                reference=bar.close, atr=vol, ready_at=bar.timestamp + timedelta(minutes=5))


def observed_quote(provider, snapshot, now):
    """Read captured IG evidence. Do not trigger REST refresh from the shadow lane."""
    ig = getattr(provider, "ig", None) or provider
    cache = getattr(ig, "_paper_quote_cache", None)
    raw = getattr(cache, "quotes", {}).get(snapshot.symbol)
    saved = (getattr(ig, "_scan_market_states", None) or {}).get(snapshot.symbol, {})
    try:
        observed_at = datetime.fromisoformat(saved["checked_at"])
        if (0 <= (now - observed_at).total_seconds() <= 120
                and saved.get("status") in {"CLOSED", "EDITS_ONLY", "ON_AUCTION", "ON_AUCTION_NO_EDITS",
                                            "OFFLINE", "SUSPENDED", "CLOSINGS_ONLY"}):
            return {"entry_veto": True}
    except (KeyError, TypeError, ValueError):
        pass
    if raw and raw.get("new_entry_allowed") is False:
        try:
            if 0 <= (now - datetime.fromisoformat(raw["received_at"])).total_seconds() <= 120:
                return {"entry_veto": True}
        except (KeyError, TypeError, ValueError):
            pass
        raw = None
    stream = getattr(ig, "stream", None)
    stream_read = getattr(stream, "paper_quote", None)
    quotes = [normalize_quote(raw, snapshot, now)]
    if callable(stream_read):
        quote = stream_read(snapshot.symbol, now=now)
        if isinstance(quote, dict) and quote.get("new_entry_allowed") is True:
            quotes.append(normalize_quote(quote, snapshot, now))
    eligible = [q for q in quotes if q["available"] and q.get("delay_status") == "REALTIME"]
    return max(eligible, key=lambda q: datetime.fromisoformat(q["quote_at"]), default={})


def execute(proposal, symbol, quote):
    """Keep the structural levels fixed and apply the shared paper risk calculation."""
    ev = dict(proposal["evidence"])
    if quote.get("entry_veto"):
        return wait("BROKER_MARKET_CLOSED", ev), None
    if not quote.get("available") or datetime.fromisoformat(quote["quote_at"]) < proposal["ready_at"]:
        return wait("FRESH_POST_CLOSE_IG_QUOTE_REQUIRED", ev, state="WAIT_QUOTE"), None
    buy = proposal["side"] == "BUY"
    fill = quote["ask"] if buy else quote["bid"]
    direction = 1 if buy else -1
    vol, stop = proposal["atr"], proposal["stop"]
    profile = get_profile(symbol)
    minimum_rr = max(profile.minimum_rr, group_policy(symbol)["minimum_rr"])
    friction = 0.02 * vol
    distance = direction * (fill - stop)
    loss = distance + friction
    reward = direction * (proposal["target"] - fill) - friction
    ev["execution"] = dict(quote_at=quote["quote_at"], bid=quote["bid"], ask=quote["ask"],
                           fill=fill, stop=stop, target=proposal["target"], stop_atr=distance / vol,
                           stop_ceiling_atr=profile.stop_ceiling, minimum_rr=minimum_rr,
                           net_rr=reward / loss if loss > 0 else None)
    exit_quote = quote["bid"] if buy else quote["ask"]
    if distance <= 0 or direction * (exit_quote - stop) <= 0:
        return wait("STOP_INVALID_AT_QUOTE", ev), None
    if distance / vol > profile.stop_ceiling:
        return wait("MAXIMUM_STOP_RISK_EXCEEDED", ev), None
    if reward / loss < minimum_rr:
        return wait("REWARD_RISK_FAILED_AT_QUOTE", ev), None
    try:
        equity = float(os.getenv("V3_DEMO_EQUITY", "1000"))
    except (TypeError, ValueError):
        equity = 0
    candidate = Candidate(symbol=symbol, side=proposal["side"], entry=fill, stop=stop,
                          target=proposal["target"], bid=quote["bid"], ask=quote["ask"],
                          atr=vol, equity=equity, contract_value_per_price_unit=1,
                          estimated_slippage=friction, quantity_step=.000001,
                          minimum_quantity=.000001, maximum_quantity=1e12,
                          quantity_unit="DEMO_PRICE_UNIT", reference_only=True, strategy_id=VERSION)
    risk = evaluate_risk(candidate, min_net_rr=minimum_rr)
    if not risk.passed:
        return wait(risk.reason, ev), None
    exposure = micro_lot(candidate, risk.metrics)
    min_loss = exposure.get("minimum_stop_usd")
    ev["risk"] = dict(risk.metrics, minimum_contract_stop_usd=min_loss, contract_source=exposure["source"])
    if exposure["source"] == "INVALID_CONTRACT_SPEC":
        return wait("MAXIMUM_RISK_INPUT_UNVERIFIED", ev), None
    if min_loss is not None and min_loss > risk.metrics["risk_budget"]:
        return wait("MINIMUM_CONTRACT_STOP_EXCEEDS_PAPER_BUDGET", ev), None
    # A second decision on the identical fill, recorded before any outcome.
    # Keep the control open so rejected opportunities remain measurable.
    limit = group_policy(symbol)["maximum_spread_to_stop"]
    ratio = (quote["ask"] - quote["bid"]) / distance
    ev["spread_stop_v1"] = dict(ratio=ratio, limit=limit, keep=0 <= ratio <= limit)
    return wait("ADMITTED", ev, state="SHADOW_OPEN", side=proposal["side"]), candidate
