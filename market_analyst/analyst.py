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
from .assets import get_asset_profile
from .contextual_evidence import assess_correlations, assess_session
from .price_action import analyze_price_action
from .technical_evidence import analyze_technical
from .volatility import analyze_volatility
from .news_macro import MacroObservation


def analyze_market(
    data: MultiTimeframeData,
    *,
    created_at: datetime,
    events: Sequence[CalendarEvent] = (),
    news: Sequence[NewsItem] = (),
    macro_factors: Sequence[MacroFactor] = (),
    execution: ExecutionQuality,
    news_macro: NewsMacroContext | None = None,
    macro_observations: Sequence[MacroObservation] = (),
) -> MarketAnalysis:
    """Create one human-facing analysis; this function never places an order."""

    trend = analyze_multi_timeframe(data)
    structure_timeframe = Timeframe.H1 if Timeframe.H1 in data.series else next(iter(data.series))
    structure_series = data.get(structure_timeframe)
    structure = analyze_market_structure(structure_series.candles, structure_timeframe)
    context = assess_context(data.symbol, events, news, macro_factors, now=created_at)
    profile = get_asset_profile(data.symbol)
    technical = analyze_technical(structure_series.candles)
    volatility = analyze_volatility(
        structure_series.candles, high_impact_news=context.has_high_impact_event,
        sensitive_asset=data.symbol in {"XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS"},
    )
    price_action = analyze_price_action(structure_series.candles, structure, technical.atr)
    correlation = assess_correlations(profile, macro_observations)
    session = assess_session(profile, created_at)
    regime = classify_market_regime(
        structure_series.candles, trend, structure,
        high_impact_news_window=context.has_high_impact_event,
    )
    return decide(
        symbol=data.symbol, created_at=created_at, price=structure_series.latest.close,
        trend=trend, structure=structure, regime=regime, context=context, execution=execution, news_macro=news_macro,
        technical=technical, price_action=price_action, volatility=volatility,
        correlation=correlation, session=session, profile=profile,
    )
