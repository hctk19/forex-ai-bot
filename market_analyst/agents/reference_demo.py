"""Explicit reference-price demo. No broker lot, balance, quote or cost is fabricated."""
from datetime import timedelta
from math import isfinite
import os
from .core import Candidate
from .runtime import calendar_clearance
from ..models import Timeframe

class ReferenceInputError(ValueError):
    def __init__(self, code, **details):
        super().__init__(code)
        self.code, self.details = code, details

def enabled():
    return os.getenv("V3_REFERENCE_DEMO_ENABLED", "false").strip().lower() == "true"

def build_candidate(analysis, snapshot, *, now, calendar_batch, related_events,
                    news_sources_verified, journal):
    if not enabled():
        raise ReferenceInputError("REFERENCE_DEMO_DISABLED")
    if Timeframe.M5 not in snapshot.series:
        raise ReferenceInputError("M5_REFERENCE_UNAVAILABLE")
    bars = snapshot.get(Timeframe.M5).candles
    if not bars:
        raise ReferenceInputError("M5_REFERENCE_EMPTY")
    bar = bars[-1]
    if bar.timestamp.utcoffset() is None:
        raise ReferenceInputError("REFERENCE_TIMESTAMP_UNVERIFIED")
    closed_at = bar.timestamp + timedelta(minutes=5)
    age = (now-closed_at).total_seconds()
    if not 0 <= age <= 300:
        raise ReferenceInputError("REFERENCE_CANDLE_NOT_CURRENT",
            candle_at=bar.timestamp.isoformat(), close_at=closed_at.isoformat(),
            close_age_seconds=age, maximum_age_seconds=300,
            source=str(getattr(snapshot.get(Timeframe.M5), 'provider', 'unknown'))[:80])
    idea = analysis.trade_idea
    atr = float(idea.setup_atr or 0)
    price = float(bar.close)
    if not all(isfinite(v) and v > 0 for v in (atr, price)):
        raise ReferenceInputError("INVALID_REFERENCE_MARKET")
    equity = float(os.getenv("V3_DEMO_EQUITY", "1000"))
    if not isfinite(equity) or equity <= 0:
        raise ReferenceInputError("INVALID_VIRTUAL_EQUITY")
    # These are disclosed stress assumptions in ATR units, not observed spreads.
    assumed_spread, assumed_slippage = atr*.04, atr*.02
    context = analysis.review_context
    h1 = context.get("timeframe_trends", {}).get("1h", {})
    trend = h1.get("direction", "unknown") if isinstance(h1, dict) else "unknown"
    news_status, blocked = calendar_clearance(calendar_batch, related_events, now)
    if not news_sources_verified and not blocked:
        news_status = "unknown"
    from .family_entry import capture_entry_context
    return Candidate(
        symbol=analysis.asset, side=analysis.decision.value,
        entry=float(idea.reference_price if idea.reference_price is not None
                    else (idea.entry_low+idea.entry_high)/2),
        stop=float(idea.invalidation), target=float(idea.targets[0]),
        target2=float(idea.targets[1]) if len(idea.targets)>1 else None,
        bid=price-assumed_spread/2, ask=price+assumed_spread/2,
        quote_age_seconds=age, atr=atr, regime=analysis.regime.value,
        trend=str(getattr(trend, "value", trend)), news_status=news_status,
        news_blocked=blocked, equity=equity, contract_value_per_price_unit=1,
        estimated_slippage=assumed_slippage, extra_cost_price_units=0,
        quantity_step=.000001, minimum_quantity=.000001,
        maximum_quantity=1e12, quantity_unit="DEMO_PRICE_UNIT",
        costs_verified=False, reference_only=True,
        confidence=float(analysis.confidence),
        entry_context=capture_entry_context(snapshot),
        paper_metrics=journal.feedback(analysis.asset, analysis.decision.value, analysis.regime.value),
    )


