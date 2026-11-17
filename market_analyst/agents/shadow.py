"""Read-only shadow bridge from existing V2 analysis into V3 agents.

Never changes V2 decisions, sends messages, or creates broker orders.
"""
from datetime import UTC, datetime
from collections.abc import Mapping
import json
import logging
from .core import Candidate
from .supervisor import review_candidate

LOG = logging.getLogger("market_analyst.agents")

def observe_analysis(analysis, execution, *, now=None, calendar_batch=None,
                     related_events=(), news_sources_verified=False, journal=None,
                     queue_notification=False):
    now = now or datetime.now(UTC)
    idea = getattr(analysis, "trade_idea", None)
    side = getattr(getattr(analysis, "decision", None), "value", "")
    if side not in {"BUY", "SELL"} or idea is None:
        LOG.info("V3_SHADOW_SKIPPED | symbol=%s | decision=%s | reason=NO_DIRECTIONAL_CANDIDATE",
                 getattr(analysis, "asset", ""), side)
        return None
    quote_timestamp = getattr(execution, "quote_timestamp", None)
    age = 999999.0
    if (isinstance(quote_timestamp, datetime) and quote_timestamp.utcoffset() is not None
            and isinstance(now, datetime) and now.utcoffset() is not None):
        age = (now - quote_timestamp).total_seconds()
    context = getattr(analysis, "review_context", {}) or {}
    technical = context.get("technical_evidence", {}) if isinstance(context, Mapping) else {}
    regime = getattr(analysis, "regime", "unknown")
    regime = getattr(regime, "value", regime)
    trends = context.get("timeframe_trends", {}) if isinstance(context, Mapping) else {}
    h1 = trends.get("1h", {}) if isinstance(trends, Mapping) else {}
    trend = h1.get("direction", "unknown") if isinstance(h1, Mapping) else "unknown"
    trend = getattr(trend, "value", trend)
    from .runtime import calendar_clearance, load_sizing
    news_status, news_blocked = calendar_clearance(calendar_batch, related_events, now)
    if not news_sources_verified and not news_blocked:
        news_status = 'unknown'
    bid, ask = getattr(execution, 'bid', None), getattr(execution, 'ask', None)
    current_reference = (bid + ask) / 2 if bid is not None and ask is not None else None
    sizing, sizing_status = load_sizing(str(getattr(analysis, 'asset', '')), now,
                                       current_reference=current_reference)
    LOG.info('V3_INPUT_STATUS | symbol=%s | calendar=%s | sizing=%s',
             getattr(analysis, 'asset', ''), news_status, sizing_status)
    candidate = Candidate(
        symbol=str(getattr(analysis, "asset", "")),
        side=side,
        entry=float(idea.reference_price if getattr(idea, "reference_price", None) is not None
                    else (idea.entry_low + idea.entry_high) / 2),
        stop=float(idea.invalidation),
        target=float(idea.targets[0]),
        bid=float(getattr(execution, "bid", None) or 0),
        ask=float(getattr(execution, "ask", None) or 0),
        quote_age_seconds=age,
        regime=str(regime),
        trend=str(trend),
        atr=float(getattr(idea, "setup_atr", None) or
                  (technical.get("setup_atr", 0) if isinstance(technical, Mapping) else 0) or 0),
        news_status=news_status, news_blocked=news_blocked,
        target2=float(idea.targets[1]) if len(idea.targets) > 1 else None,
        paper_metrics=journal.metrics() if journal else {},
        **sizing,
    )
    result = review_candidate(candidate)
    LOG.info("V3_SHADOW_REVIEW | symbol=%s | side=%s | result=%s | blockers=%s | live_allowed=false",
             candidate.symbol, side, result["decision"], ",".join(result["blockers"]))
    LOG.info("V3_SHADOW_DECISIONS | %s", json.dumps(result, allow_nan=False))
    if journal is not None:
        journal.record_review(result, now)
        opened = (journal.open(candidate, result, now, queue_notification=True)
                  if queue_notification else journal.open(candidate, result, now))
        result["paper_opened"] = opened
        LOG.info('V3_PAPER_JOURNAL | symbol=%s | opened=%s | live_allowed=false', candidate.symbol, opened)
    return result

