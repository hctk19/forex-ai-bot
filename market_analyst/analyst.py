"""One analysis-only orchestration path for the V2 market analyst."""

from __future__ import annotations

from dataclasses import asdict, replace
from datetime import datetime
from math import isfinite
from typing import Mapping, Sequence

from .assets import get_asset_profile
from .context import CalendarEvent, MacroFactor, NewsItem, assess_context
from .contextual_evidence import assess_correlations, assess_session
from .data_integrity import assess_price_family_coherence
from .decision import ExecutionQuality, decide
from .market_data import MultiTimeframeData
from .market_regime import classify_market_regime
from .market_structure import MarketStructureAnalysis, analyze_market_structure
from .models import MarketAnalysis, Timeframe
from .multi_timeframe import analyze_multi_timeframe
from .news_macro import MacroObservation, NewsMacroContext
from .price_action import analyze_price_action
from .technical_evidence import TechnicalAssessment, analyze_technical
from .volatility import analyze_volatility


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
    confirmed_target_breakouts: Sequence[Mapping[str, object]] = (),
) -> MarketAnalysis:
    """Create one human-facing analysis; this function never places an order."""

    trend = analyze_multi_timeframe(data)
    context_timeframe = Timeframe.H1 if Timeframe.H1 in data.series else next(iter(data.series))
    context_series = data.get(context_timeframe)
    context_structure = analyze_market_structure(context_series.candles, context_timeframe)

    entry_structures = _entry_structures(data)
    m15_structure = entry_structures.get(Timeframe.M15)
    m5_structure = entry_structures.get(Timeframe.M5)
    entry_structure = (
        m15_structure if m15_structure and m15_structure.zones
        else m5_structure or m15_structure
    )
    entry_zones = tuple(
        zone
        for timeframe in (Timeframe.M15, Timeframe.M5)
        for zone in entry_structures.get(timeframe, _empty_structure(timeframe)).zones
    )
    h4_structure = (
        analyze_market_structure(data.get(Timeframe.H4).candles, Timeframe.H4)
        if Timeframe.H4 in data.series else None
    )
    planning_zones = tuple((entry_zones + tuple(context_structure.zones) + tuple(h4_structure.zones if h4_structure else ())))

    context = assess_context(data.symbol, events, news, macro_factors, now=created_at)
    profile = get_asset_profile(data.symbol)
    technical = analyze_technical(context_series.candles)
    setup_technical, setup_atr_timeframe = _setup_technical(data, technical, context_timeframe)
    volatility = analyze_volatility(
        context_series.candles, high_impact_news=context.has_high_impact_event,
        sensitive_asset=data.symbol in {"XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS"},
    )
    price_action = analyze_price_action(context_series.candles, context_structure, technical.atr)
    entry_price_action = (
        analyze_price_action(
            data.get(entry_structure.timeframe).candles,
            entry_structure,
            setup_technical.atr,
        )
        if entry_structure is not None else None
    )
    correlation = assess_correlations(profile, macro_observations)
    session = assess_session(profile, created_at)
    regime = classify_market_regime(
        context_series.candles, trend, context_structure,
        high_impact_news_window=context.has_high_impact_event,
    )
    reference_price, reference_source = _reference_price(data, execution, context_timeframe)
    analysis = decide(
        symbol=data.symbol, created_at=created_at, price=reference_price,
        trend=trend, structure=context_structure, regime=regime, context=context,
        execution=execution, news_macro=news_macro, technical=technical,
        price_action=price_action, volatility=volatility,
        correlation=correlation, session=session, profile=profile,
        entry_zones=entry_zones, planning_zones=planning_zones,
        setup_atr=setup_technical.atr, reference_price_source=reference_source,
        confirmed_target_breakouts=confirmed_target_breakouts,
    )
    news_notes = tuple(news_macro.data_quality_notes) if news_macro else ()
    review_context = _review_context(
        data=data, profile=profile, trend=trend, technical=technical,
        setup_technical=setup_technical, setup_atr_timeframe=setup_atr_timeframe,
        context_structure=context_structure, entry_structure=entry_structure,
        h4_structure=h4_structure, price_action=price_action,
        entry_price_action=entry_price_action, volatility=volatility,
        news_macro=news_macro, macro_observations=macro_observations,
        correlation=correlation, session=session, execution=execution,
        events=events, reference_price=reference_price,
        reference_source=reference_source,
    )
    if confirmed_target_breakouts:
        review_context["confirmed_target_breakouts"] = tuple(
            confirmed_target_breakouts
        )
    return replace(
        analysis,
        data_quality_notes=tuple(dict.fromkeys((*analysis.data_quality_notes, *news_notes))),
        # ``decide`` attaches its runtime gate audit here.  Keep that telemetry
        # when adding the richer context used by final AI review and diagnostics.
        review_context={**dict(analysis.review_context), **review_context},
    )


def _reference_price(
    data: MultiTimeframeData, execution: ExecutionQuality, context_timeframe: Timeframe,
) -> tuple[float, str]:
    if execution.reference_price is not None and isfinite(execution.reference_price) and execution.reference_price > 0:
        return execution.reference_price, execution.reference_price_source or "Canlı bid/ask orta fiyatı"
    for timeframe, source in (
        (Timeframe.M5, "M5 kapanmış mum"),
        (Timeframe.M15, "M15 kapanmış mum"),
        (Timeframe.H1, "H1 kapanmış mum"),
    ):
        if timeframe in data.series:
            return data.get(timeframe).latest.close, source
    return data.get(context_timeframe).latest.close, f"{context_timeframe.value} kapanmış mum"


def _entry_structures(data: MultiTimeframeData) -> dict[Timeframe, MarketStructureAnalysis]:
    return {
        timeframe: analyze_market_structure(data.get(timeframe).candles, timeframe)
        for timeframe in (Timeframe.M15, Timeframe.M5)
        if timeframe in data.series
    }


def _setup_technical(
    data: MultiTimeframeData, context_technical: TechnicalAssessment,
    context_timeframe: Timeframe,
) -> tuple[TechnicalAssessment, Timeframe]:
    if Timeframe.M15 in data.series:
        assessment = analyze_technical(data.get(Timeframe.M15).candles)
        if assessment.atr > 0:
            return assessment, Timeframe.M15
    return context_technical, context_timeframe


def _empty_structure(timeframe: Timeframe) -> MarketStructureAnalysis:
    from .market_structure import LiquiditySweep, StructureBias
    return MarketStructureAnalysis(timeframe, StructureBias.INSUFFICIENT_DATA, (), (), (), LiquiditySweep.NONE, ())


def _review_context(**items) -> dict[str, object]:
    data: MultiTimeframeData = items["data"]
    trend = items["trend"]
    technical = items["technical"]
    setup_technical = items["setup_technical"]
    news_macro = items["news_macro"]
    integrity = assess_price_family_coherence(data)
    return {
        "asset_class": items["profile"].asset_class.value,
        "reference_price": items["reference_price"],
        "reference_price_source": items["reference_source"],
        "setup_atr_timeframe": items["setup_atr_timeframe"].value,
        "timeframe_trends": {
            timeframe.value: asdict(assessment)
            for timeframe, assessment in trend.assessments.items()
        },
        "technical_evidence": {
            "context_timeframe": items["context_structure"].timeframe.value,
            "indicators": [asdict(indicator) for indicator in technical.indicators],
            "atr": technical.atr, "adx": technical.adx,
            "adx_previous": technical.adx_previous,
            "adx_slope": technical.adx_slope,
            "adx_state": technical.adx_state.value,
            "setup_atr": setup_technical.atr,
        },
        "market_structure": {
            "context": asdict(items["context_structure"]),
            "entry": asdict(items["entry_structure"]) if items["entry_structure"] else None,
            "h4": asdict(items["h4_structure"]) if items["h4_structure"] else None,
        },
        "price_action": {
            "context": asdict(items["price_action"]),
            "entry": asdict(items["entry_price_action"]) if items["entry_price_action"] else None,
        },
        "volatility": asdict(items["volatility"]),
        "news_semantic_evidence": [asdict(event) for event in news_macro.events] if news_macro else [],
        "news_macro_narrative": news_macro.narrative if news_macro else "Haber/makro bağlamı mevcut değil.",
        "economic_calendar_events": [asdict(event) for event in news_macro.related_calendar_events] if news_macro else [],
        "macro_observations": [asdict(item) for item in items["macro_observations"]],
        "correlation_evidence": asdict(items["correlation"]),
        "session": asdict(items["session"]),
        "execution": asdict(items["execution"]),
        "chase_protection": "passed",
        "news_articles_count": len(news_macro.events) if news_macro else 0,
        "closed_candle_timeframes": [timeframe.value for timeframe in data.series],
        "latest_closed_candles": {
            timeframe.value: {
                "timestamp": series.latest.timestamp.isoformat(),
                "close": series.latest.close,
                "provider": series.provider,
            }
            for timeframe, series in data.series.items()
        },
        "data_integrity": integrity.as_context(),
    }
