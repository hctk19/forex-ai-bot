from .core import Finding, positive_finite

def evaluate(c):
    if c.target2 is not None and (not positive_finite(c.target2) or
            (c.side == 'BUY' and c.target2 <= c.target) or
            (c.side == 'SELL' and c.target2 >= c.target)):
        return Finding('strategy', False, 'INVALID_SECOND_TARGET')
    if c.side == "BUY" and not (c.stop < c.entry < c.target):
        return Finding("strategy", False, "INVALID_BUY_LEVEL_ORDER")
    if c.side == "SELL" and not (c.target < c.entry < c.stop):
        return Finding("strategy", False, "INVALID_SELL_LEVEL_ORDER")
    regime = c.regime.lower()
    if regime in {"unknown", "news_driven", "manipulation", "compression"}:
        return Finding("strategy", False, "UNSUPPORTED_OR_UNCONFIRMED_REGIME")
    if regime in {"strong_trend", "weak_trend", "breakout", "expansion"}:
        if c.trend.lower() not in ({"bullish"} if c.side == "BUY" else {"bearish"}):
            return Finding("strategy", False, "TREND_NOT_ALIGNED")
    elif regime not in {"range", "mean_reversion"}:
        return Finding("strategy", False, "UNRECOGNIZED_REGIME")
    return Finding("strategy", True, "REGIME_COMPATIBLE", {"regime": regime})

