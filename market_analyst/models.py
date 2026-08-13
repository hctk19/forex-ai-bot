"""Canonical domain models for V2 market analysis.

The models in this module are provider- and broker-independent.  Keeping the
analysis contract here prevents technical, news, and AI layers from inventing
incompatible dictionaries at runtime.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from math import isfinite
from typing import Mapping, Sequence


class Decision(str, Enum):
    """The only recommendations the analyst is allowed to issue."""

    BUY = "BUY"
    SELL = "SELL"
    WAIT = "WAIT"
    NO_TRADE = "NO_TRADE"


class SetupQuality(str, Enum):
    A_PLUS = "A+"
    A = "A"
    B = "B"


class WaitSeverity(str, Enum):
    HARD_BLOCK = "HARD_BLOCK"
    SOFT_CONFLICT = "SOFT_CONFLICT"
    NOT_READY = "NOT_READY"


class Timeframe(str, Enum):
    WEEKLY = "1w"
    DAILY = "1d"
    H4 = "4h"
    H1 = "1h"
    M15 = "15m"
    M5 = "5m"


class MarketRegime(str, Enum):
    STRONG_TREND = "strong_trend"
    WEAK_TREND = "weak_trend"
    RANGE = "range"
    COMPRESSION = "compression"
    EXPANSION = "expansion"
    MEAN_REVERSION = "mean_reversion"
    NEWS_DRIVEN = "news_driven"
    MANIPULATION = "manipulation"
    BREAKOUT = "breakout"
    ACCUMULATION = "accumulation"
    DISTRIBUTION = "distribution"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Candle:
    """A normalized, completed OHLCV candle."""

    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None

    def __post_init__(self) -> None:
        prices = (self.open, self.high, self.low, self.close)
        if not all(isfinite(value) and value > 0 for value in prices):
            raise ValueError("Candle OHLC values must be finite and positive.")
        if self.high < max(self.open, self.close, self.low):
            raise ValueError("Candle high cannot be below open, close, or low.")
        if self.low > min(self.open, self.close, self.high):
            raise ValueError("Candle low cannot be above open, close, or high.")
        if self.volume is not None and (not isfinite(self.volume) or self.volume < 0):
            raise ValueError("Candle volume cannot be negative.")


@dataclass(frozen=True)
class PriceZone:
    """A support, resistance, supply, demand, or liquidity zone."""

    label: str
    lower: float
    upper: float
    timeframe: Timeframe
    kind: str
    strength: int
    rationale: str

    def __post_init__(self) -> None:
        if self.lower > self.upper:
            raise ValueError("Zone lower price cannot exceed upper price.")
        if not 0 <= self.strength <= 100:
            raise ValueError("Zone strength must be in the range 0..100.")


@dataclass(frozen=True)
class ConfidenceBreakdown:
    """Evidence scores, each independently bounded to 0..100."""

    technical: int
    macro: int
    news: int
    liquidity: int
    trend: int
    execution: int
    structure: int = 50
    volatility: int = 50
    correlation: int = 50
    session: int = 50

    def __post_init__(self) -> None:
        for label, value in self.as_dict().items():
            if not 0 <= value <= 100:
                raise ValueError(f"{label} confidence must be in the range 0..100.")

    def as_dict(self) -> Mapping[str, int]:
        return {
            "technical": self.technical,
            "macro": self.macro,
            "news": self.news,
            "liquidity": self.liquidity,
            "trend": self.trend,
            "execution": self.execution,
            "structure": self.structure,
            "volatility": self.volatility,
            "correlation": self.correlation,
            "session": self.session,
        }


@dataclass(frozen=True)
class AnalysisReason:
    """One traceable piece of evidence supporting or weakening a decision."""

    category: str
    summary: str
    impact: int
    source: str

    def __post_init__(self) -> None:
        if not -100 <= self.impact <= 100:
            raise ValueError("Reason impact must be in the range -100..100.")


@dataclass(frozen=True)
class TradeIdea:
    """Human-facing price levels.  This is not an execution order."""

    entry_low: float
    entry_high: float
    invalidation: float
    targets: Sequence[float]
    risk_note: str
    target_rationales: Sequence[str] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.entry_low > self.entry_high:
            raise ValueError("Entry range is invalid.")
        if not self.targets:
            raise ValueError("A trade idea requires at least one target.")


@dataclass(frozen=True)
class MarketAnalysis:
    """Complete, explainable recommendation returned by the V2 analyst."""

    asset: str
    created_at: datetime
    decision: Decision
    confidence: int
    regime: MarketRegime
    confidence_breakdown: ConfidenceBreakdown
    summary: str
    reasons_for: Sequence[AnalysisReason] = field(default_factory=tuple)
    reasons_against: Sequence[AnalysisReason] = field(default_factory=tuple)
    invalidation_conditions: Sequence[str] = field(default_factory=tuple)
    waiting_conditions: Sequence[str] = field(default_factory=tuple)
    zones: Sequence[PriceZone] = field(default_factory=tuple)
    trade_idea: TradeIdea | None = None
    data_quality_notes: Sequence[str] = field(default_factory=tuple)
    setup_quality: SetupQuality = SetupQuality.B
    wait_severity: WaitSeverity | None = None

    def __post_init__(self) -> None:
        if not self.asset:
            raise ValueError("Asset is required.")
        if not 0 <= self.confidence <= 100:
            raise ValueError("Confidence must be in the range 0..100.")
        if self.decision in {Decision.BUY, Decision.SELL} and self.trade_idea is None:
            raise ValueError("BUY and SELL analyses require a human trade idea.")
        if self.decision in {Decision.WAIT, Decision.NO_TRADE} and self.trade_idea is not None:
            raise ValueError("WAIT and NO_TRADE analyses cannot include a trade idea.")
