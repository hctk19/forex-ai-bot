"""Explainable, analysis-only market intelligence system.

This package intentionally contains no broker, order-routing, or automatic
position-management capability.  Its output is an auditable market analysis
for a human trader.
"""

from .analyst import analyze_market
from .models import Decision, MarketAnalysis

__all__ = ["Decision", "MarketAnalysis", "analyze_market"]
