from .core import Finding

def evaluate(c):
    if c.news_blocked:
        return Finding("macro_news", False, "HIGH_IMPACT_EVENT_WINDOW")
    if c.news_status.lower() not in {"clear", "verified_clear"}:
        return Finding("macro_news", False, "NEWS_STATUS_UNVERIFIED")
    if c.strategy_id.startswith('instrument_v1_'):
        from ..instrument_news import validate_context
        from datetime import datetime
        try:now=datetime.fromisoformat(c.strategy_evidence['evaluated_at'])
        except (KeyError,ValueError,TypeError):
            return Finding('macro_news',False,'INSTRUMENT_NEWS_CONTEXT_INVALID')
        ok,reason=validate_context(c.news_context,c.symbol,now)
        return Finding('macro_news',ok,reason,dict(
            digest=c.news_context.get('digest'),source_coverage=c.news_context.get('source_coverage'),
            articles=c.news_context.get('evaluated_count'),price_direction_inferred=False))
    return Finding("macro_news", True, "NEWS_WINDOW_CLEAR")
