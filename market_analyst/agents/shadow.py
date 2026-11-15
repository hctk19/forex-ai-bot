"""Read-only shadow bridge from existing V2 analysis into V3 agents.

Never changes V2 decisions, sends messages, or creates broker orders.
"""
from datetime import UTC, datetime
import logging
from .core import Candidate
from .supervisor import review_candidate

LOG = logging.getLogger("market_analyst.agents")

def observe_analysis(analysis, execution, *, now=None):
    now = now or datetime.now(UTC)
    idea = getattr(analysis, "trade_idea", None)
    side = getattr(getattr(analysis, "decision", None), "value", "")
    if side not in {"BUY", "SELL"} or idea is None:
        return None
    quote_timestamp = getattr(execution, "quote_timestamp", None)
    age = max(0.0, (now - quote_timestamp).total_seconds()) if quote_timestamp else 999999.0
    context = getattr(analysis, "review_context", {}) or {}
    technical = context.get("technical_evidence", {}) if isinstance(context, dict) else {}
    regime = getattr(getattr(analysis, "market_regime", None), "value", "unknown")
    if regime == "unknown":
        regime = str(context.get("regime", "unknown")) if isinstance(context, dict) else "unknown"
    # Conservative: no verified calendar clearance or broker contract size
    # is available in this bridge, so the supervisor must NOT approve trades.
    candidate = Candidate(
        symbol=str(getattr(analysis, "asset", "")),
        side=side,
        entry=float((idea.entry_low + idea.entry_high) / 2),
        stop=float(idea.invalidation),
        target=float(idea.targets[0]),
        bid=float(getattr(execution, "bid", None) or 0),
        ask=float(getattr(execution, "ask", None) or 0),
        quote_age_seconds=age,
        regime=regime,
        trend="unknown",
        atr=float(technical.get("setup_atr", 0) or 0) if isinstance(technical, dict) else 0,
        news_status="unknown",
        equity=0,
        contract_value_per_price_unit=0,
    )
    result = review_candidate(candidate)
    LOG.info("V3_SHADOW_REVIEW | symbol=%s | side=%s | result=%s | blockers=%s | live_allowed=false",
             candidate.symbol, side, result["decision"], ",".join(result["blockers"]))
    return result
