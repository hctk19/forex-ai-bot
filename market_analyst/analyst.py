"""One analysis-only orchestration path for the V2 market analyst."""

from __future__ import annotations

from datetime import datetime
from typing import Sequence

from .context import CalendarEvent, MacroFactor, NewsItem, assess_context
from .decision import ExecutionQuality, decide
from .market_data import MultiTimeframeData
from .market_regime import classify_market_regime
from .market_structure import analyze_market_structure
from .models import MarketAnalysis, Timeframe
from .multi_timeframe import analyze_multi_timeframe
from .news_macro import NewsMacroContext


def analyze_market(
    data: MultiTimeframeData,
    *,
    created_at: datetime,
    events: Sequence[CalendarEvent] = (),
    news: Sequence[NewsItem] = (),
    macro_factors: Sequence[MacroFactor] = (),
    execution: ExecutionQuality,
    news_macro: NewsMacroContext | None = None,
) -> MarketAnalysis:
    """Create one human-facing analysis; this function never places an order."""

    trend = analyze_multi_timeframe(data)
    structure_timeframe = Timeframe.H1 if Timeframe.H1 in data.series else next(iter(data.series))
    structure_series = data.get(structure_timeframe)
    structure = analyze_market_structure(structure_series.candles, structure_timeframe)
    context = assess_context(data.symbol, events, news, macro_factors, now=created_at)
    regime = classify_market_regime(
        structure_series.candles, trend, structure,
        high_impact_news_window=context.has_high_impact_event,
    )
    return decide(
        symbol=data.symbol, created_at=created_at, price=structure_series.latest.close,
        trend=trend, structure=structure, regime=regime, context=context, execution=execution, news_macro=news_macro,
    )
