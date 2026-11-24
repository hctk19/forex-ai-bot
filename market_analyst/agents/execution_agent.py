from .core import Finding, nonnegative_finite

def evaluate(c):
    if not nonnegative_finite(c.estimated_slippage, c.extra_cost_price_units):
        return Finding("execution", False, "INVALID_COST_INPUT")
    spread = c.ask - c.bid
    risk = abs(c.entry - c.stop)
    if spread < 0 or risk <= 0:
        return Finding("execution", False, "INVALID_SPREAD_OR_STOP")
    if spread / risk > 0.15:
        return Finding("execution", False, "SPREAD_TOO_LARGE_RELATIVE_TO_STOP", {"spread_to_stop": spread / risk})
    if abs(c.entry - (c.ask if c.side == "BUY" else c.bid)) > max(spread * 3, c.atr * 0.5):
        return Finding("execution", False, "ENTRY_TOO_FAR_FROM_QUOTE")
    if c.strategy_id.startswith('instrument_v1_'):
        from ..instrument_profiles import get_profile
        p=get_profile(c.symbol)
        fill=c.ask if c.side=='BUY' else c.bid
        stop_atr=abs(fill-c.stop)/c.atr if c.atr>0 else 0
        if not p.stop_floor<=stop_atr<=p.stop_ceiling:
            return Finding('execution',False,'INSTRUMENT_EXECUTABLE_STOP_OUTSIDE_PROFILE',
                           dict(stop_atr=stop_atr,minimum=p.stop_floor,maximum=p.stop_ceiling))
    return Finding("execution", True, "PAPER_OBSERVED_SPREAD_UNVERIFIED_FULL_COSTS" if c.cost_evidence.get("applied") else "DEMO_ASSUMED_COSTS_ACCEPTABLE" if c.reference_only else "EXECUTION_COST_ACCEPTABLE",
                   {"spread": spread, "spread_to_stop": spread / risk,
                    "stop_atr": risk / c.atr if c.atr > 0 else None,
                    "entry_distance_atr": abs(c.entry-(c.ask if c.side == 'BUY' else c.bid))/c.atr if c.atr > 0 else None})


