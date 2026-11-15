from .core import Finding

def evaluate(c):
    if c.news_blocked:
        return Finding("macro_news", False, "HIGH_IMPACT_EVENT_WINDOW")
    if c.news_status.lower() not in {"clear", "verified_clear"}:
        return Finding("macro_news", False, "NEWS_STATUS_UNVERIFIED")
    return Finding("macro_news", True, "NEWS_WINDOW_CLEAR")
