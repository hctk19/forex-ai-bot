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


class TradeAIVerdict(str, Enum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    NO_OPINION = "NO_OPINION"


class TradeWebResearchStatus(str, Enum):
    RESEARCHED = "RESEARCHED"
    NO_RELEVANT_CURRENT_INFO = "NO_RELEVANT_CURRENT_INFO"
    UNAVAILABLE = "UNAVAILABLE"


class TradeWebBias(str, Enum):
    SUPPORTS = "SUPPORTS"
    CONTRADICTS = "CONTRADICTS"
    MIXED = "MIXED"
    NEUTRAL = "NEUTRAL"
    INSUFFICIENT = "INSUFFICIENT"


class TradeWebStance(str, Enum):
    SUPPORTS = "SUPPORTS"
    CONTRADICTS = "CONTRADICTS"
    NEUTRAL = "NEUTRAL"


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
class TradeTarget:
    """One real market-zone target and its deterministic sanity metrics."""

    target_price: float
    rr: float
    distance: float
    atr_multiple: float
    source_zone: str
    rationale: str

    def __post_init__(self) -> None:
        numeric = (self.target_price, self.rr, self.distance, self.atr_multiple)
        if not isfinite(self.target_price) or self.target_price <= 0:
            raise ValueError("Trade target price must be finite and positive.")
        if not all(isfinite(value) and value >= 0 for value in numeric[1:]):
            raise ValueError("Trade target metrics must be finite and non-negative.")


@dataclass(frozen=True)
class TargetBreakoutWatchPlan:
    """A real near target that may be retired only after break-and-retest."""

    zone_lower: float
    zone_upper: float
    zone_timeframe: Timeframe
    zone_label: str
    zone_kind: str
    zone_strength: int
    breakout_buffer: float
    farther_target_price: float
    farther_target_rr: float

    def __post_init__(self) -> None:
        values = (
            self.zone_lower, self.zone_upper, self.breakout_buffer,
            self.farther_target_price, self.farther_target_rr,
        )
        if not all(isfinite(value) and value >= 0 for value in values):
            raise ValueError("Target breakout watch metrics must be finite and non-negative.")
        if self.zone_lower <= 0 or self.zone_upper < self.zone_lower:
            raise ValueError("Target breakout watch zone must be positive and ordered.")
        if self.farther_target_price <= 0:
            raise ValueError("Target breakout watch requires a positive farther target.")
        if not 0 <= self.zone_strength <= 100:
            raise ValueError("Target breakout watch strength must be in 0..100.")


@dataclass(frozen=True)
class TradePlanValidation:
    """Deterministic validation; invalid structure is rejected, never clamped."""

    is_valid: bool
    reference_price: float
    reference_price_source: str
    setup_atr: float
    stop_distance: float
    stop_atr_multiple: float
    stop_percent: float
    minimum_rr: float
    tp_rr_values: Sequence[float] = field(default_factory=tuple)
    problems: Sequence[str] = field(default_factory=tuple)
    notes: Sequence[str] = field(default_factory=tuple)
    target_breakout_watch: TargetBreakoutWatchPlan | None = None

    def __post_init__(self) -> None:
        numeric = (
            self.reference_price, self.setup_atr, self.stop_distance,
            self.stop_atr_multiple, self.stop_percent, self.minimum_rr,
        )
        if not all(isfinite(value) and value >= 0 for value in numeric):
            raise ValueError("Trade-plan validation metrics must be finite and non-negative.")
        if not all(isfinite(value) and value >= 0 for value in self.tp_rr_values):
            raise ValueError("Target RR values must be finite and non-negative.")


@dataclass(frozen=True)
class TradeWebSourceItem:
    title: str
    publisher: str
    url: str
    published_at: datetime | None
    relevance: str
    stance: TradeWebStance

    def __post_init__(self) -> None:
        if not self.title.strip() or not self.publisher.strip() or not self.url.strip():
            raise ValueError("Web research source requires title, publisher, and URL.")
        if self.published_at is not None and self.published_at.tzinfo is None:
            raise ValueError("Web research source timestamp must include a timezone when provided.")


@dataclass(frozen=True)
class TradeWebResearch:
    status: TradeWebResearchStatus
    summary: str
    supports_trade: Sequence[str]
    contradicts_trade: Sequence[str]
    critical_risks: Sequence[str]
    upcoming_events: Sequence[str]
    source_items: Sequence[TradeWebSourceItem]
    freshness_assessment: str
    overall_web_bias: TradeWebBias
    confidence: int
    researched_at: datetime

    def __post_init__(self) -> None:
        if not 0 <= self.confidence <= 100:
            raise ValueError("Web research confidence must be in the range 0..100.")
        if self.researched_at.tzinfo is None:
            raise ValueError("Web research timestamp must include a timezone.")


@dataclass(frozen=True)
class TradeAIReview:
    """Structured final AI opinion; it cannot modify direction or price levels."""

    verdict: TradeAIVerdict
    confidence: int
    summary: str
    decision_reason: str
    technical_assessment: str
    structure_assessment: str
    level_assessment: str
    news_macro_assessment: str
    risk_assessment: str
    warnings: Sequence[str]
    levels_plausible: bool
    risk_acceptable: bool
    model: str
    reviewed_at: datetime
    available: bool = True
    web_research: TradeWebResearch | None = None
    timing: str = "ENTER_NOW"
    evidence_balance: str = "SUPPORTS"
    data_quality_acceptable: bool = True
    event_risk_acceptable: bool = True
    correlation_consistent: bool = True
    session_execution_acceptable: bool = True
    holistic_assessment: str = ""
    entry_instruction: str = ""
    hold_instruction: str = ""
    exit_instruction: str = ""
    invalidation_instruction: str = ""
    rr_assessment: str = ""

    def __post_init__(self) -> None:
        if not 0 <= self.confidence <= 100:
            raise ValueError("AI review confidence must be in the range 0..100.")


@dataclass(frozen=True)
class TradeIdea:
    """Human-facing price levels.  This is not an execution order."""

    entry_low: float
    entry_high: float
    invalidation: float
    targets: Sequence[float]
    risk_note: str
    target_rationales: Sequence[str] = field(default_factory=tuple)
    reference_price: float | None = None
    reference_price_source: str = "unknown"
    setup_atr: float | None = None
    target_details: Sequence[TradeTarget] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.entry_low > self.entry_high:
            raise ValueError("Entry range is invalid.")
        if not self.targets:
            raise ValueError("A trade idea requires at least one target.")
        prices = (self.entry_low, self.entry_high, self.invalidation, *self.targets)
        if not all(isfinite(value) and value > 0 for value in prices):
            raise ValueError("Trade idea prices must be finite and positive.")
        if self.reference_price is not None and (not isfinite(self.reference_price) or self.reference_price <= 0):
            raise ValueError("Reference price must be finite and positive when provided.")
        if self.setup_atr is not None and (not isfinite(self.setup_atr) or self.setup_atr <= 0):
            raise ValueError("Setup ATR must be finite and positive when provided.")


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
    trade_plan_validation: TradePlanValidation | None = None
    ai_review: TradeAIReview | None = None
    review_context: Mapping[str, object] = field(default_factory=dict, compare=False)
    web_research: TradeWebResearch | None = None

    def __post_init__(self) -> None:
        if not self.asset:
            raise ValueError("Asset is required.")
        if not 0 <= self.confidence <= 100:
            raise ValueError("Confidence must be in the range 0..100.")
        if self.decision in {Decision.BUY, Decision.SELL} and self.trade_idea is None:
            raise ValueError("BUY and SELL analyses require a human trade idea.")
        if self.decision in {Decision.WAIT, Decision.NO_TRADE} and self.trade_idea is not None:
            raise ValueError("WAIT and NO_TRADE analyses cannot include a trade idea.")
