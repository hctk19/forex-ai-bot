"""Runnable V2 scanner with the complete production analysis path."""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .analyst import analyze_market
from .assets import list_asset_profiles
from .context import CalendarEvent, MacroFactor, NewsItem, Sentiment
from .cooldown import PersistentCooldown
from .market_data import TwelveDataUnavailable, TwelveDataV2Provider
from .memory import AnalysisMemory
from .models import Timeframe
from .news_macro import (
    Direction, FinancialModelingPrepCalendarSource, IntradayMarketState, MacroObservation,
    NewsMacroContext, NewsMacroIntelligence, OpenAISemanticInterpreter, RssNewsSource, SourceArticle,
)
from .reporting import render_telegram_analysis
from .runner import build_provider_snapshot

LOG = logging.getLogger("market_analyst")


def main() -> None:
    _configure_logging()
    interval = int(os.getenv("SCAN_INTERVAL_SEC", "300"))
    once = os.getenv("RUN_ONCE", "false").lower() == "true"
    while True:
        scan_once()
        if once:
            return
        time.sleep(interval)


def scan_once(*, provider=None, articles=None, calendar=None, observations=None) -> dict[str, int]:
    """Run provider -> technical -> semantic news/macro -> decision -> delivery."""
    provider = provider or TwelveDataV2Provider()
    calendar = tuple(calendar) if calendar is not None else _calendar_events()
    articles = tuple(articles) if articles is not None else _source_articles()
    observations = tuple(observations) if observations is not None else _macro_observations(provider)
    interpreter = OpenAISemanticInterpreter()
    intelligence = NewsMacroIntelligence()
    state_dir = Path(os.getenv("V2_STATE_DIR", "."))
    state_dir.mkdir(parents=True, exist_ok=True)
    memory = AnalysisMemory(state_dir / "market_analyst.db")
    cooldown = PersistentCooldown(state_dir / "market_analyst.db", int(os.getenv("ALERT_COOLDOWN_MINUTES", "60")))
    counts = {"BUY": 0, "SELL": 0, "WAIT": 0, "NO_TRADE": 0, "DATA_UNAVAILABLE": 0, "COOLDOWN": 0, "ERROR": 0}

    for profile in list_asset_profiles():
        try:
            now = datetime.now(UTC)
            snapshot = build_provider_snapshot(profile.symbol, provider)
            market_state = _market_state(snapshot)
            news_macro = intelligence.build(
                profile.symbol, articles, calendar, observations, interpreter,
                now=now, market_state=market_state,
            )
            events, news, macro = _decision_context(news_macro)
            execution = provider.execution_quality(snapshot)
            analysis = analyze_market(
                snapshot, created_at=now, events=events, news=news, macro_factors=macro,
                execution=execution, news_macro=news_macro,
            )
            counts[analysis.decision.value] += 1
            LOG.info(json.dumps({"symbol": profile.symbol, "decision": analysis.decision.value, "confidence": analysis.confidence, "news_macro": news_macro.narrative}))
            if analysis.decision.value in {"BUY", "SELL"}:
                if not cooldown.allows(profile.symbol, analysis.decision.value, now=now):
                    counts["COOLDOWN"] += 1
                    LOG.info("cooldown_active symbol=%s decision=%s", profile.symbol, analysis.decision.value)
                    continue
                if _notify(render_telegram_analysis(analysis)):
                    cooldown.mark_sent(profile.symbol, analysis.decision.value, now=now)
                    memory.record(analysis)
        except TwelveDataUnavailable:
            counts["DATA_UNAVAILABLE"] += 1
            LOG.warning("%s skipped | data unavailable", profile.symbol)
        except Exception as exc:
            counts["ERROR"] += 1
            LOG.exception("scan_error symbol=%s error=%s", profile.symbol, exc)
    LOG.info(json.dumps({"event": "scan_complete", "assets": len(list_asset_profiles()), **counts}))
    return counts


def _calendar_events():
    now = datetime.now(UTC)
    return tuple(FinancialModelingPrepCalendarSource().fetch(now - timedelta(hours=1), now + timedelta(days=1)))


def _source_articles() -> tuple[SourceArticle, ...]:
    feeds = [item.strip() for item in os.getenv("NEWS_RSS_URLS", "").split(",") if item.strip()]
    articles = []
    for configured in feeds:
        name, separator, url = configured.partition("|")
        if not separator:
            name, url = configured, configured
        try:
            articles.extend(RssNewsSource(name, url).fetch())
        except Exception as exc:
            LOG.warning("news_source_unavailable source=%s error=%s", url, exc)
    return tuple(articles)


def _macro_observations(provider) -> tuple[MacroObservation, ...]:
    observations = []
    for symbol in ("DXY", "US10Y", "VIX"):
        try:
            observations.append(provider.macro_observation(symbol))
        except Exception as exc:
            LOG.warning("macro_source_unavailable symbol=%s error=%s", symbol, exc)
    return tuple(observations)


def _market_state(snapshot) -> IntradayMarketState:
    timeframe = Timeframe.H1 if Timeframe.H1 in snapshot.series else min(snapshot.series, key=lambda item: len(snapshot.get(item).candles))
    candles = snapshot.get(timeframe).candles
    latest = candles[-1]
    baseline = candles[-min(24, len(candles))].close
    change = ((latest.close - baseline) / baseline * 100) if baseline else 0.0
    recent = candles[-min(30, len(candles)):]
    high, low = max(item.high for item in recent), min(item.low for item in recent)
    tolerance = max((high - low) * .1, latest.close * .001)
    direction = Direction.BULLISH if change > .05 else Direction.BEARISH if change < -.05 else Direction.NEUTRAL
    return IntradayMarketState(snapshot.symbol, change, direction, high - latest.close <= tolerance, latest.close - low <= tolerance, snapshot.fetched_at, "V2 closed candles")


def _decision_context(context: NewsMacroContext):
    events = tuple(CalendarEvent(item.title, item.scheduled_at, item.impact, item.affected_assets, item.title) for item in context.related_calendar_events)
    sentiment = {Direction.BULLISH: Sentiment.BULLISH, Direction.BEARISH: Sentiment.BEARISH, Direction.NEUTRAL: Sentiment.NEUTRAL, Direction.UNKNOWN: Sentiment.NEUTRAL}
    news = tuple(
        NewsItem(event.summary, event.latest_at, sentiment[impact.direction], impact.strength, (context.symbol,), "NewsMacroIntelligence")
        for event in context.events for impact in event.impacts if impact.asset == context.symbol
    )
    macro = tuple(MacroFactor(item.factor, sentiment[item.direction], item.strength, item.rationale) for item in context.macro_evidence)
    return events, news, macro


def _notify(text: str) -> bool:
    if os.getenv("V2_TELEGRAM_ENABLED", "false").lower() != "true":
        return False
    from telegram_engine import send_telegram
    send_telegram(text)
    return True


def _configure_logging() -> None:
    if not logging.getLogger().handlers:
        logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
