"""Forward PAPER exposure on a fixed 0.01 lot. No order or sizing side effects."""
from fractions import Fraction
import json
import math
import os


LOT = Fraction(1, 100)
CAP = Fraction(1, 200)
SPEC_KEY = "V3_PAPER_USD_TICK_SPECS"
FIELDS = ("tick_size", "usd_loss_per_tick_one_lot", "usd_profit_per_tick_one_lot",
          "minimum_lot", "lot_step")


def _number(value, *, allow_zero=False):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError
    # Exact decimal arithmetic for the volume grid and unrounded cap comparison.
    return Fraction(str(value))


def _amount(value):
    converted = float(value)
    if not math.isfinite(converted) or (value and not converted):
        raise ValueError
    return converted


def assess(symbol, side, entry, stop, target, friction, equity, *, override=None):
    """Check an executable quote fill and a single target against 0.5% of USD equity.

    Spread is already reflected in the entry. Friction is an additional simulated
    distance in price units, charged once. Both tick values must be explicit in
    USD per full lot. A passing model cannot verify actual broker fills or fees.
    """
    result = dict(version="v51_risk_v1", lots=float(LOT), cap_fraction=float(CAP),
                  budget_usd=None, stop_usd=None, target_usd=None, costs_verified=False)

    def finish(status, reason):
        return dict(result, status=status, reason=reason)

    try:
        budget = CAP * _number(equity)
        result["budget_usd"] = _amount(budget)
        entry, stop, target = map(_number, (entry, stop, target))
        friction = _number(friction, allow_zero=True)
    except (ValueError, OverflowError):
        return finish("REJECT", "INVALID_INPUT")
    if not isinstance(symbol, str) or not symbol.strip() or side not in ("BUY", "SELL"):
        return finish("REJECT", "INVALID_INPUT")
    direction = 1 if side == "BUY" else -1
    distance = direction * (entry - stop)
    reward = direction * (target - entry) - friction
    if distance <= 0 or reward <= 0:
        return finish("REJECT", "INVALID_STOP_OR_NET_REWARD")

    try:
        specs = json.loads(os.getenv(SPEC_KEY, "{}")) if override is None else {symbol:override}
        if not isinstance(specs, dict):
            raise ValueError
        if symbol not in specs:
            return finish("UNKNOWN", "MISSING_USD_TICK_SPEC")
        spec = specs[symbol]
        if not isinstance(spec, dict):
            raise ValueError
        missing = [name for name in FIELDS if name not in spec or spec[name] is None]
        if missing:
            result["missing_fields"] = missing
            return finish("UNKNOWN", "INCOMPLETE_USD_TICK_SPEC")
        tick, loss_tick, profit_tick, minimum, step = (_number(spec[name]) for name in FIELDS)
    except (ValueError, OverflowError, RecursionError):
        return finish("UNKNOWN", "INVALID_USD_TICK_SPEC")

    result["contract"] = {name: spec[name] for name in FIELDS}
    if LOT < minimum or (LOT - minimum) % step:
        return finish("REJECT", "LOT_OUTSIDE_BROKER_GRID")
    loss = LOT * (distance + friction) * loss_tick / tick
    profit = LOT * reward * profit_tick / tick
    try:
        result.update(stop_usd=_amount(loss), target_usd=_amount(profit))
    except (ValueError, OverflowError):
        return finish("UNKNOWN", "USD_AMOUNT_OUT_OF_RANGE")
    if loss > budget:
        return finish("REJECT", "USD_RISK_CAP_EXCEEDED")
    return finish("PASS", "WITHIN_CONFIGURED_RISK")
