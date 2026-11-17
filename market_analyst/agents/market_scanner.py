from .core import Finding, positive_finite, nonnegative_finite

def evaluate(c):
    ok = bool(c.symbol.strip()) and c.side in {"BUY", "SELL"} and positive_finite(c.entry, c.stop, c.target, c.bid, c.ask) and nonnegative_finite(c.quote_age_seconds, c.atr)
    if not ok:
        return Finding("market_scanner", False, "INVALID_OR_MISSING_MARKET_DATA")
    if c.bid > c.ask:
        return Finding("market_scanner", False, "CROSSED_QUOTE")
    maximum_age = 300 if c.reference_only else 30
    if c.quote_age_seconds > maximum_age:
        return Finding("market_scanner", False, "STALE_QUOTE")
    return Finding("market_scanner", True,
                   "COMPLETED_CANDLE_REFERENCE_ONLY" if c.reference_only else "MARKET_DATA_VALID",
                   {"reference_only": c.reference_only, "age_seconds": c.quote_age_seconds})


