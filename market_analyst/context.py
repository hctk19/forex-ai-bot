"""News, calendar, macro, and execution context for analysis-only decisions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Sequence


class Sentiment(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"


@dataclass(frozen=True)
class CalendarEvent:
    title: str
    scheduled_at: datetime
    impact: str
    affected_assets: Sequence[str]
    summary: str = ""

    @property
    def is_high_impact(self) -> bool:
        return self.impact.lower() == "high"


@dataclass(frozen=True)
class NewsItem:
    headline: str
    published_at: datetime
    sentiment: Sentiment
    relevance: int
    affected_assets: Sequence[str]
    source: str

    def __post_init__(self) -> None:
        if not 0 <= self.relevance <= 100:
            raise ValueError("News relevance must be in the range 0..100.")


@dataclass(frozen=True)
class MacroFactor:
    name: str
    sentiment: Sentiment
    strength: int
    rationale: str

    def __post_init__(self) -> None:
        if not 0 <= self.strength <= 100:
            raise ValueError("Macro strength must be in the range 0..100.")


@dataclass(frozen=True)
class ContextAssessment:
    news_score: int
    macro_score: int
    blocking_events: Sequence[CalendarEvent]
    relevant_news: Sequence[NewsItem]
    macro_factors: Sequence[MacroFactor]
    rationale: Sequence[str]

    @property
    def has_high_impact_event(self) -> bool:
        return bool(self.blocking_events)


def assess_context(
    symbol: str,
    events: Sequence[CalendarEvent] = (),
    news: Sequence[NewsItem] = (),
    macro_factors: Sequence[MacroFactor] = (),
    *,
    now: datetime | None = None,
    event_window_minutes: int = 45,
) -> ContextAssessment:
    """Produce transparent news/macro evidence from already-normalized inputs.

    Fetching from FMP, RSS, or another source belongs in a future provider
    adapter.  This pure layer means every score can be reproduced and audited.
    """

    if now is None:
        now = datetime.now().astimezone()
    symbol_assets = _asset_tokens(symbol)
    blocking = tuple(
        event for event in events
        if event.is_high_impact
        and _is_relevant(event.affected_assets, symbol_assets)
        and abs((event.scheduled_at - now).total_seconds()) <= event_window_minutes * 60
    )
    relevant_news = tuple(item for item in news if _is_relevant(item.affected_assets, symbol_assets))
    weighted_sentiment = sum(_sentiment_value(item.sentiment) * item.relevance for item in relevant_news)
    news_score = max(0, min(100, 50 + round(weighted_sentiment / max(1, len(relevant_news) * 2))))
    macro_score = _macro_score(macro_factors)
    rationale: list[str] = []
    if blocking:
        rationale.append(f"Risk penceresinde {len(blocking)} yüksek etkili takvim verisi bulunuyor.")
    if relevant_news:
        rationale.append(f"Bağlamsal değerlendirmeye {len(relevant_news)} ilgili haber katkı sağladı.")
    if macro_factors:
        rationale.append(f"Bağlamsal değerlendirmeye {len(macro_factors)} makro faktör katkı sağladı.")
    if not rationale:
        rationale.append("Normalize edilmiş haber, takvim veya makro bağlam sağlanmadı; güven değerlendirmesi temkinli tutuluyor.")
    return ContextAssessment(news_score, macro_score, blocking, relevant_news, tuple(macro_factors), tuple(rationale))


def _asset_tokens(symbol: str) -> set[str]:
    if "/" in symbol:
        return set(symbol.split("/")) | {symbol}
    return {symbol}


def _is_relevant(affected_assets: Sequence[str], tokens: set[str]) -> bool:
    return bool(tokens.intersection(asset.upper() for asset in affected_assets))


def _sentiment_value(sentiment: Sentiment) -> int:
    return {Sentiment.BULLISH: 1, Sentiment.BEARISH: -1, Sentiment.NEUTRAL: 0}[sentiment]


def _macro_score(factors: Sequence[MacroFactor]) -> int:
    if not factors:
        return 50
    value = sum(_sentiment_value(factor.sentiment) * factor.strength for factor in factors)
    return max(0, min(100, 50 + round(value / len(factors))))
