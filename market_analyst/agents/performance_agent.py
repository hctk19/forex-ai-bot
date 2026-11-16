from .core import Finding

def evaluate(c):
    metrics = c.paper_metrics
    reason = 'PAPER_SAMPLE_INSUFFICIENT' if metrics.get('sample', 0) < 20 else 'PAPER_STATISTICS_ONLY_NOT_LIVE_EXPECTANCY'
    return Finding('performance', True, reason, metrics)

