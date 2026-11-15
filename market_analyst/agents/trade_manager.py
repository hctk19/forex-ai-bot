from .core import Finding

def evaluate(c):
    # No live position data is passed to the offline review.
    return Finding("trade_manager", True, "PAPER_MONITORING_ONLY_NO_BROKER_ACTION")
