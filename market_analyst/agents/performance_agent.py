from .core import Finding

def evaluate(c):
    # Profitability cannot be inferred from one candidate. Journal integration
    # and out-of-sample backtesting are separate prerequisites.
    return Finding("performance", True, "PERFORMANCE_UNVERIFIED_BACKTEST_REQUIRED")
