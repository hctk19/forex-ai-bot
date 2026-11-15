from .core import Finding

def evaluate(c):
    metrics = c.paper_metrics
    if metrics.get('open', 0) >= 5:
        return Finding('trade_manager', False, 'PAPER_PORTFOLIO_LIMIT', metrics)
    return Finding('trade_manager', True, 'PAPER_JOURNAL_MONITORING_NO_BROKER_ACTION', metrics)

