"""Optional bridge from the existing data/news utilities to the V2 analyst.

It deliberately contains no broker API, order creation, or position tracking.
"""

from __future__ import annotations

from datetime import UTC, datetime
from dataclasses import dataclass
import logging
import os
from typing import Callable, Mapping, Sequence

from .analyst import analyze_market
from .context import CalendarEvent, NewsItem
from .data_integrity import (
    assess_price_family_coherence, normalize_commodity_price_family,
)
from .decision import ExecutionQuality
from .market_data import CandleSeries, MarketDataUnavailable, MultiTimeframeData, normalize_candles
from .models import MarketAnalysis, Timeframe
from .reporting import render_telegram_analysis
from .yfinance_provider import REQUIRED_HISTORY, YFinanceProvider


LOG = logging.getLogger("market_analyst.runner")


TIMEFRAME_INTERVALS: Mapping[Timeframe, str] = {
    Timeframe.WEEKLY: "1week",
    Timeframe.DAILY: "1day",
    Timeframe.H4: "4h",
    Timeframe.H1: "1h",
    Timeframe.M15: "15min",
    Timeframe.M5: "5min",
}


@dataclass(frozen=True)
class PrescanCandidate:
    symbol: str
    tier: str
    score: float
    has_cached_data: bool


DEEP_REFRESH_SECONDS: Mapping[str, Mapping[Timeframe, int]] = {
    "HOT": {
        Timeframe.WEEKLY: 604800, Timeframe.DAILY: 86400, Timeframe.H4: 43200,
        Timeframe.H1: 14400, Timeframe.M15: 3600, Timeframe.M5: 1800,
    },
    "WARM": {
        Timeframe.WEEKLY: 604800, Timeframe.DAILY: 86400, Timeframe.H4: 43200,
        Timeframe.H1: 21600, Timeframe.M15: 7200, Timeframe.M5: 14400,
    },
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


def build_provider_snapshot(
    symbol: str,
    provider,
    *,
    limit: int = 260,
    timeframes: Sequence[Timeframe] = tuple(TIMEFRAME_INTERVALS),
    refresh_seconds: Mapping[Timeframe, int] | None = None,
) -> MultiTimeframeData:
    fetched_at = datetime.now(UTC)
    series = {}
    unavailable: dict[Timeframe, str] = {}
    is_commodity = bool(
        hasattr(provider, "is_commodity_symbol")
        and provider.is_commodity_symbol(symbol)
    )
    is_index = bool(
        hasattr(provider, "is_index_symbol")
        and provider.is_index_symbol(symbol)
    )
    requested_timeframes = tuple(timeframes)
    if is_commodity or is_index:
        bootstrap_priority = {
            Timeframe.M5: 0, Timeframe.M15: 1, Timeframe.H1: 2,
            Timeframe.H4: 3, Timeframe.DAILY: 4, Timeframe.WEEKLY: 5,
        }
        requested_timeframes = tuple(sorted(
            requested_timeframes, key=lambda item: bootstrap_priority[item],
        ))
    for timeframe in requested_timeframes:
        try:
            requested_limit = analysis_history_limit(provider, symbol, timeframe, limit)
            kwargs = {"minimum_refresh_seconds": refresh_seconds[timeframe]} if refresh_seconds and timeframe in refresh_seconds else {}
            candles = tuple(provider.get_completed_candles(symbol, timeframe, requested_limit, **kwargs))[-requested_limit:]
        except MarketDataUnavailable as exc:
            if not (is_commodity or is_index):
                raise
            # Commodity/index scalp families can tolerate explicitly optional
            # higher-timeframe context outages. Collect the outage first and
            # validate the completed snapshot after all primary timeframes are
            # fetched; never fabricate a missing candle.
            unavailable[timeframe] = str(exc)
            continue
        except Exception as exc:
            raise MarketDataUnavailable(f"{symbol} {timeframe.value} data unavailable: {exc}") from exc
        if candles:
            if len(candles) > requested_limit:
                raise AssertionError(f"Analyzer candle bound exceeded for {symbol} {timeframe.value}.")
            if hasattr(provider, "record_analyzer_rows"):
                provider.record_analyzer_rows(symbol, len(candles))
            effective_provider = (
                provider.effective_provider_name(symbol, timeframe)
                if hasattr(provider, "effective_provider_name")
                else provider.__class__.__name__
            )
            series[timeframe] = CandleSeries(symbol, timeframe, candles, effective_provider, fetched_at)
    missing_timeframes = [
        timeframe for timeframe in requested_timeframes if timeframe not in series
    ]
    # The V2 execution thesis is M5/M15 primary. H1/H4 are context.  When IG
    # historical allowance is unavailable, do not erase an otherwise fresh
    # commodity scalp snapshot merely because context has not accumulated yet.
    # M5 and M15 remain mandatory; no H1/H4 candle is ever fabricated.
    optional_context = bool(
        is_commodity
        and os.getenv("COMMODITY_HTF_CONTEXT_OPTIONAL", "true").lower() == "true"
        and set(missing_timeframes).issubset({Timeframe.H1, Timeframe.H4})
        and bool(missing_timeframes)
        and all(
            timeframe in series
            for timeframe in (
                Timeframe.M5, Timeframe.M15, Timeframe.DAILY, Timeframe.WEEKLY,
            )
        )
    )
    optional_d1_h4_context = bool(
        not optional_context
        and is_commodity
        and os.getenv("COMMODITY_D1_H4_CONTEXT_OPTIONAL", "true").lower() == "true"
        and bool(missing_timeframes)
        and set(missing_timeframes).issubset({Timeframe.DAILY, Timeframe.H4})
        and all(
            timeframe in series
            for timeframe in (
                Timeframe.M5, Timeframe.M15, Timeframe.H1, Timeframe.WEEKLY,
            )
        )
    )
    optional_index_h4_context = bool(
        is_index
        and os.getenv("INDEX_H4_CONTEXT_OPTIONAL", "true").lower() == "true"
        and bool(missing_timeframes)
        and set(missing_timeframes).issubset({Timeframe.H4})
        and all(
            timeframe in series
            for timeframe in (
                Timeframe.M5, Timeframe.M15, Timeframe.H1,
                Timeframe.DAILY, Timeframe.WEEKLY,
            )
        )
    )
    optional_h4_only = bool(
        not optional_context
        and not optional_d1_h4_context
        and is_commodity
        and os.getenv("COMMODITY_H4_CONTEXT_OPTIONAL", "true").lower() == "true"
        and missing_timeframes == [Timeframe.H4]
        and all(
            timeframe in series
            for timeframe in (
                Timeframe.M5, Timeframe.M15, Timeframe.H1,
                Timeframe.DAILY, Timeframe.WEEKLY,
            )
        )
    )
    if missing_timeframes and not (
        optional_context or optional_d1_h4_context or optional_h4_only
        or optional_index_h4_context
    ):
        missing = [timeframe.value for timeframe in missing_timeframes]
        detail = " || ".join(
            f"{timeframe.value}={reason}" for timeframe, reason in unavailable.items()
        )
        raise MarketDataUnavailable(
            f"{symbol} incomplete snapshot; missing {', '.join(missing)}"
            + (f" | detail={detail}" if detail else "")
        )
    if optional_context:
        LOG.info(
            "COMMODITY_HTF_CONTEXT_OPTIONAL | symbol=%s | action=ANALYZE_WITHOUT_MISSING_HTF | "
            "missing=%s | required_primary=M5,M15 | context=D1,W1",
            symbol, ",".join(item.value for item in missing_timeframes),
        )
    elif optional_d1_h4_context:
        LOG.info(
            "COMMODITY_D1_H4_CONTEXT_OPTIONAL | symbol=%s | action=ANALYZE_WITHOUT_D1_H4 | "
            "missing=%s | required_primary=M5,M15,H1 | context=W1",
            symbol, ",".join(item.value for item in missing_timeframes),
        )
    elif optional_h4_only:
        LOG.info(
            "COMMODITY_H4_CONTEXT_OPTIONAL | symbol=%s | action=ANALYZE_WITHOUT_H4 | "
            "required_primary=M5,M15,H1 | context=D1,W1",
            symbol,
        )
    elif optional_index_h4_context:
        LOG.info(
            "INDEX_H4_CONTEXT_OPTIONAL | symbol=%s | action=ANALYZE_WITHOUT_H4 | "
            "required_primary=M5,M15,H1 | context=D1,W1",
            symbol,
        )
    snapshot = MultiTimeframeData(symbol, series, fetched_at)
    if is_commodity:
        normalization = normalize_commodity_price_family(snapshot)
        LOG.info(
            "COMMODITY_PRICE_NORMALIZATION | symbol=%s | result=%s | "
            "anchor=%s | anchor_providers=%s | scales=%s | raw_latest=%s | "
            "normalized_latest=%s | blockers=%s",
            symbol,
            "NORMALIZED" if normalization.applied else (
                "PASSTHROUGH" if normalization.passed else "BLOCK"
            ),
            (
                f"{normalization.anchor_price:.8g}"
                if normalization.anchor_price is not None else "not_required"
            ),
            ",".join(normalization.anchor_providers) or "none",
            ",".join(
                f"{timeframe}:{scale:g}"
                for timeframe, scale in normalization.scales.items()
            ) or "none",
            ",".join(
                f"{timeframe}:{price:.8g}"
                for timeframe, price in normalization.raw_latest_prices.items()
            ) or "none",
            ",".join(
                f"{timeframe}:{price:.8g}"
                for timeframe, price in normalization.normalized_latest_prices.items()
            ) or "none",
            ",".join(item.split(":", 1)[0] for item in normalization.blockers)
            or "none",
        )
        if not normalization.passed:
            if hasattr(provider, "record_price_family_integrity"):
                provider.record_price_family_integrity(symbol, normalization)
            raise MarketDataUnavailable(
                f"{symbol} PRICE_FAMILY_NORMALIZATION_BLOCK | "
                + " | ".join(normalization.blockers)
            )
        snapshot = normalization.data
        if hasattr(provider, "record_commodity_price_normalization"):
            provider.record_commodity_price_normalization(symbol, normalization)
        integrity = assess_price_family_coherence(snapshot)
        if hasattr(provider, "record_price_family_integrity"):
            provider.record_price_family_integrity(symbol, integrity)
        LOG.info(
            "PRICE_FAMILY_INTEGRITY | symbol=%s | result=%s | max_ratio=%s | "
            "allowed_ratio=%.2f | providers=%s | blockers=%s",
            symbol, "PASS" if integrity.passed else "BLOCK",
            f"{integrity.max_ratio:.4f}" if integrity.max_ratio is not None else "unknown",
            integrity.allowed_ratio,
            ",".join(f"{key}:{value}" for key, value in integrity.providers.items()),
            ",".join(item.split(":", 1)[0] for item in integrity.blockers) or "none",
        )
        if not integrity.passed:
            raise MarketDataUnavailable(
                f"{symbol} PRICE_FAMILY_INTEGRITY_BLOCK | " + " | ".join(integrity.blockers)
            )
    return snapshot


def analysis_history_limit(provider, symbol: str, timeframe: Timeframe, default: int = 260) -> int:
    """Bound Yahoo analyzer history while preserving explicit test/custom limits."""
    if default != 260:
        return default
    if hasattr(provider, "analysis_history_limit"):
        routed = provider.analysis_history_limit(symbol, timeframe, default)
        if routed is not None:
            return max(1, int(routed))
    if isinstance(provider, YFinanceProvider):
        return REQUIRED_HISTORY[timeframe]
    if hasattr(provider, "provider_name") and provider.provider_name(symbol) == "yfinance":
        return REQUIRED_HISTORY[timeframe]
    return default


def rank_cached_candidates(symbols: Sequence[str], provider, *, limit: int = 260) -> tuple[PrescanCandidate, ...]:
    """Rank all assets from persistent cached technical data without HTTP."""
    candidates = [_rank_cached_symbol(symbol, provider, limit) for symbol in symbols]
    tier_order = {"HOT": 2, "WARM": 1, "COLD": 0}
    return tuple(sorted(candidates, key=lambda item: (tier_order[item.tier], item.score, item.symbol), reverse=True))


def _rank_cached_symbol(symbol: str, provider, limit: int) -> PrescanCandidate:
    series = []
    for timeframe in (Timeframe.M15, Timeframe.H1, Timeframe.M5):
        candles = provider.cached_candles(symbol, timeframe, limit, allow_stale=True)
        if candles and len(candles) >= 2:
            series.append((timeframe, candles))
    if not series:
        return PrescanCandidate(symbol, "COLD", -100.0, False)
    momentum = 0.0
    coverage = len(series)
    for timeframe, candles in series:
        lookback = candles[-min(12, len(candles))].close
        if lookback:
            weight = {Timeframe.H1: 1.5, Timeframe.M15: 1.0, Timeframe.M5: .5}[timeframe]
            momentum += abs((candles[-1].close - lookback) / lookback * 100) * weight
    score = momentum * 20 + coverage * 8
    tier = "HOT" if momentum >= .30 else "WARM" if momentum >= .08 or coverage >= 2 else "COLD"
    return PrescanCandidate(symbol, tier, round(score, 4), True)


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
