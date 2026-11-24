"""Typed, serializable contracts for V3 offline agent decisions."""
from dataclasses import dataclass, field
from math import isfinite

@dataclass(frozen=True)
class Candidate:
    symbol: str
    side: str
    entry: float
    stop: float
    target: float
    bid: float
    ask: float
    regime: str = "unknown"
    trend: str = "unknown"
    quote_age_seconds: float = 0.0
    atr: float = 0.0
    news_status: str = "unknown"
    news_blocked: bool = False
    equity: float = 0.0
    contract_value_per_price_unit: float = 0.0
    estimated_slippage: float = 0.0
    extra_cost_price_units: float = 0.0
    quantity_step: float = 0.0
    minimum_quantity: float = 0.0
    maximum_quantity: float = 0.0
    target2: float | None = None
    paper_metrics: dict = field(default_factory=dict)
    quantity_unit: str = 'UNVERIFIED'
    costs_verified: bool = False
    reference_only: bool = False
    confidence: float = 0.0
    entry_context: dict = field(default_factory=dict)
    strategy_id: str = 'legacy_v3'
    strategy_evidence: dict = field(default_factory=dict)
    cost_evidence: dict = field(default_factory=dict)
    news_context: dict = field(default_factory=dict)
    portfolio_context: dict = field(default_factory=dict)

@dataclass(frozen=True)
class Finding:
    agent: str
    passed: bool
    reason: str
    metrics: dict = field(default_factory=dict)

def positive_finite(*values):
    try:
        return all(not isinstance(v, bool) and isfinite(v) and v > 0 for v in values)
    except (TypeError, ValueError, OverflowError):
        return False

def nonnegative_finite(*values):
    try:
        return all(not isinstance(v, bool) and isfinite(v) and v >= 0 for v in values)
    except (TypeError, ValueError, OverflowError):
        return False

