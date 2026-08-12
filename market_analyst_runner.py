"""Optional bridge from the existing data/news utilities to the V2 analyst.

It deliberately contains no broker API, order creation, or position tracking.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Callable, Mapping, Sequence

from .analyst import analyze_market
from .context import CalendarEvent, NewsItem
from .decision import ExecutionQuality
from .market_data import CandleSeries, MultiTimeframeData, TwelveDataUnavailable, normalize_candles
from .models import MarketAnalysis, Timeframe
from .reporting import render_telegram_analysis


TIMEFRAME_INTERVALS: Mapping[Timeframe, str] = {
    Timeframe.WEEKLY: "1week",
    Timeframe.DAILY: "1day",
    Timeframe.H4: "4h",
    Timeframe.H1: "1h",
    Timeframe.M15: "15min",
    Timeframe.M5: "5min",
}


def build_snapshot(
    symbol: str,
    fetch_candles: Callable[[str, str, int], Sequence[Mapping[str, object]] | None],
    *,
    limit: int = 260,
    timeframes: Sequence[Timeframe] = tuple(TIMEFRAME_INTERVALS),
) -> MultiTimeframeData:
    """Fetch and normalize all requested timeframes, excluding the live candle.

    Existing provider helpers return candles in ascending order and do not mark
    close status.  The newest returned candle is therefore conservatively
    excluded; all prior records are marked completed for V2 normalization.
    """

    fetched_at = datetime.now(UTC)
    series: dict[Timeframe, CandleSeries] = {}
    for timeframe in timeframes:
        raw = fetch_candles(symbol, TIMEFRAME_INTERVALS[timeframe], limit)
        if not raw or len(raw) < 2:
            continue
        completed = [
            {**candle, "timestamp": candle["datetime"], "completed": True}
            for candle in raw[:-1]
        ]
        series[timeframe] = normalize_candles(
            completed, symbol=symbol, timeframe=timeframe, provider="configured_provider", fetched_at=fetched_at,
        )
    return MultiTimeframeData(symbol=symbol, series=series, fetched_at=fetched_at)


def build_provider_snapshot(symbol: str, provider, *, limit: int = 260, timeframes: Sequence[Timeframe] = tuple(TIMEFRAME_INTERVALS)) -> MultiTimeframeData:
    fetched_at = datetime.now(UTC)
    series = {}
    for timeframe in timeframes:
        try:
            candles = tuple(provider.get_completed_candles(symbol, timeframe, limit))
        except TwelveDataUnavailable:
            raise
        except Exception as exc:
            raise TwelveDataUnavailable(f"{symbol} {timeframe.value} data unavailable: {exc}") from exc
        if candles:
            series[timeframe] = CandleSeries(symbol, timeframe, candles, provider.__class__.__name__, fetched_at)
    missing = [timeframe.value for timeframe in timeframes if timeframe not in series]
    if missing:
        raise TwelveDataUnavailable(f"{symbol} incomplete snapshot; missing {', '.join(missing)}")
    return MultiTimeframeData(symbol, series, fetched_at)


def analyze_with_existing_services(
    symbol: str,
    fetch_candles: Callable[[str, str, int], Sequence[Mapping[str, object]] | None],
    *,
    events: Sequence[CalendarEvent] = (),
    news: Sequence[NewsItem] = (),
    execution: ExecutionQuality,
) -> MarketAnalysis:
    """Run an analysis from injected services; suitable for CLI or scheduler use."""

    snapshot = build_snapshot(symbol, fetch_candles)
    return analyze_market(
        snapshot,
        created_at=datetime.now(UTC),
        events=events,
        news=news,
        execution=execution,
    )


def notify_analysis(analysis: MarketAnalysis, sender: Callable[[str], object]) -> object:
    """Send a finished analysis through an injected notifier such as Telegram."""

    return sender(render_telegram_analysis(analysis))
