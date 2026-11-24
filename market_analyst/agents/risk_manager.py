from .core import Finding, positive_finite, nonnegative_finite

def evaluate(c, *, min_net_rr=1.5, max_risk_fraction=0.005):
    if c.side not in {'BUY', 'SELL'} or not positive_finite(c.entry, c.stop, c.target, c.bid, c.ask):
        return Finding('risk_manager', False, 'INVALID_RISK_MARKET_INPUT')
    if not positive_finite(c.equity, c.contract_value_per_price_unit, min_net_rr, max_risk_fraction):
        return Finding("risk_manager", False, "POSITION_SIZING_INPUT_UNAVAILABLE")
    if not nonnegative_finite(c.estimated_slippage, c.extra_cost_price_units):
        return Finding("risk_manager", False, "INVALID_COST_INPUT")
    if c.strategy_id.startswith('instrument_v1_'):
        from ..instrument_profiles import get_profile
        min_net_rr=max(min_net_rr,get_profile(c.symbol).minimum_rr)
    # BUY enters at ask, exits at bid; SELL enters at bid, exits at ask.
    # Entry is a reference level, not a guaranteed executable fill.
    executable_entry = max(c.entry, c.ask) if c.side == "BUY" else min(c.entry, c.bid)
    spread = c.ask - c.bid
    # Conservative round-trip friction in price units. The quote-side entry
    # adjustment is already reflected in executable_entry; do not add spread twice.
    friction = c.estimated_slippage + c.extra_cost_price_units
    if c.side == "BUY":
        loss = executable_entry - c.stop + friction
        gain = c.target - executable_entry - friction
    else:
        loss = c.stop - executable_entry + friction
        gain = executable_entry - c.target - friction
    if loss <= 0 or gain <= 0:
        return Finding("risk_manager", False, "NO_POSITIVE_NET_REWARD")
    rr = gain / loss
    if rr < min_net_rr:
        return Finding("risk_manager", False, "NET_RR_BELOW_THRESHOLD", {"net_rr": round(rr, 4)})
    risk_budget = c.equity * max_risk_fraction
    units = risk_budget / (loss * c.contract_value_per_price_unit)
    if not positive_finite(units):
        return Finding("risk_manager", False, "INVALID_POSITION_SIZE")
    metrics = {"net_rr": round(rr, 4), "max_units_unrounded": units, "risk_budget": risk_budget, "entry_reference": executable_entry, "spread": spread}
    if any((c.quantity_step, c.minimum_quantity, c.maximum_quantity)):
        if not positive_finite(c.quantity_step, c.minimum_quantity, c.maximum_quantity):
            return Finding('risk_manager', False, 'INVALID_BROKER_QUANTITY_LIMITS')
        from .runtime import rounded_quantity
        quantity = rounded_quantity(units, c.quantity_step, c.minimum_quantity, c.maximum_quantity)
        if quantity <= 0:
            return Finding('risk_manager', False, 'MINIMUM_QUANTITY_EXCEEDS_RISK_BUDGET')
        metrics['paper_quantity'] = quantity
        metrics['quantity_unit'] = c.quantity_unit
        metrics['rounded_risk'] = quantity * loss * c.contract_value_per_price_unit
    return Finding("risk_manager", True, "PAPER_RISK_APPROVED", metrics)

