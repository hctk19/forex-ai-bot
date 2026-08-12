"""Provider-independent, closed-candle market data contract for V2.

This module does not call an API.  Provider adapters will later implement the
HistoricalDataProvider protocol and pass their raw responses through the
normalizer below.  Keeping this boundary strict prevents live/incomplete
candles from leaking into a historical analysis decision.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Iterable, Mapping, Protocol, Sequence
import os
import time
import json
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .models import Candle, Timeframe


class MarketDataError(ValueError):
    """Raised when a provider response cannot become trustworthy V2 data."""


class HistoricalDataProvider(Protocol):
    """Interface which every future live or historical provider must implement."""

    def get_completed_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        limit: int,
    ) -> Sequence[Candle]:
        """Return ascending, completed candles only; never include a live candle."""


class TwelveDataV2Provider:
    """V2 provider with closed-candle normalization and active HTF caching."""

    BASE_URL = "https://api.twelvedata.com"
    INTERVALS = {
        Timeframe.WEEKLY: "1week", Timeframe.DAILY: "1day", Timeframe.H4: "4h",
        Timeframe.H1: "1h", Timeframe.M15: "15min", Timeframe.M5: "5min",
    }

    def __init__(self, api_key: str | None = None, *, timeout: int = 20, htf_cache_seconds: int = 900) -> None:
        self.api_key = api_key or os.getenv("TWELVE_KEY", "").strip()
        self.timeout = timeout
        self.htf_cache_seconds = htf_cache_seconds
        self._cache: dict[tuple[str, Timeframe, int], tuple[float, tuple[Candle, ...]]] = {}

    def get_completed_candles(self, symbol: str, timeframe: Timeframe, limit: int) -> Sequence[Candle]:
        key = (symbol, timeframe, limit)
        if timeframe in {Timeframe.WEEKLY, Timeframe.DAILY, Timeframe.H4, Timeframe.H1}:
            cached = self._cache.get(key)
            if cached and time.monotonic() - cached[0] < self.htf_cache_seconds:
                return cached[1]
        if not self.api_key:
            raise MarketDataError("TWELVE_KEY is required by the V2 market data provider.")
        payload = self._get("time_series", {"symbol": symbol, "interval": self.INTERVALS[timeframe], "outputsize": limit + 1, "apikey": self.api_key, "format": "JSON"})
        values = payload.get("values")
        if not isinstance(values, list) or len(values) < 2:
            raise MarketDataError(f"Twelve Data returned no usable candles for {symbol} {timeframe.value}: {payload.get('message', 'empty response')}")
        # Twelve Data returns newest first. The newest item may still be live.
        closed = []
        for item in reversed(values[1:]):
            closed.append({
                "timestamp": _provider_timestamp(item["datetime"]), "open": item["open"], "high": item["high"],
                "low": item["low"], "close": item["close"], "volume": item.get("volume"), "completed": True,
            })
        candles = tuple(normalize_candles(closed, symbol=symbol, timeframe=timeframe, provider="twelvedata-v2").candles)
        if timeframe in {Timeframe.WEEKLY, Timeframe.DAILY, Timeframe.H4, Timeframe.H1}:
            self._cache[key] = (time.monotonic(), candles)
        return candles

    def execution_quality(self, snapshot: "MultiTimeframeData"):
        from .decision import ExecutionQuality
        now = datetime.now(UTC)
        ages = [(now - series.latest.timestamp).total_seconds() for series in snapshot.series.values()]
        fresh = bool(ages) and min(ages) <= 3600
        coverage = len(snapshot.series) / len(self.INTERVALS)
        notes = [] if fresh else ["The most recent completed candle is older than one hour."]
        spread_ok = False
        spread_score = 0
        try:
            quote = self._get("quote", {"symbol": snapshot.symbol, "apikey": self.api_key})
            bid, ask = float(quote["bid"]), float(quote["ask"])
            midpoint = (bid + ask) / 2
            spread_bps = ((ask - bid) / midpoint * 10_000) if midpoint else float("inf")
            maximum = float(os.getenv("MAX_SPREAD_BPS", "8"))
            spread_ok = 0 <= spread_bps <= maximum
            spread_score = max(0, round(20 * (1 - min(spread_bps, maximum) / maximum))) if maximum else 0
            if not spread_ok:
                notes.append(f"Live spread {spread_bps:.2f} bps exceeds the {maximum:.2f} bps limit.")
        except Exception as exc:
            notes.append(f"Live bid/ask is unavailable: {exc}")
        score = round(30 + coverage * 35 + (15 if fresh else 0) + spread_score)
        return ExecutionQuality(min(100, score), spread_ok, fresh, tuple(notes))

    def macro_observation(self, symbol: str):
        from .news_macro import MacroObservation
        provider_symbol = os.getenv(f"MACRO_SYMBOL_{symbol}", symbol)
        item = self._get("quote", {"symbol": provider_symbol, "apikey": self.api_key})
        value = float(item["close"])
        previous = float(item["previous_close"])
        change = ((value - previous) / previous * 100) if previous else 0.0
        return MacroObservation(symbol, value, change, datetime.now(UTC), "Twelve Data quote")

    def _get(self, endpoint: str, params: Mapping[str, object]) -> Mapping[str, object]:
        request = Request(f"{self.BASE_URL}/{endpoint}?{urlencode(params)}", headers={"User-Agent": "ForexAIAnalyst/2.0"})
        with urlopen(request, timeout=self.timeout) as response:
            payload = json.loads(response.read())
        if not isinstance(payload, Mapping):
            raise MarketDataError(f"Unexpected Twelve Data response for {endpoint}.")
        return payload


def _provider_timestamp(value: object) -> str:
    raw = str(value)
    if len(raw) == 10:
        return raw + "T00:00:00+00:00"
    return raw if ("+" in raw[-6:] or raw.endswith("Z")) else raw.replace(" ", "T") + "+00:00"


@dataclass(frozen=True)
class CandleSeries:
    """Validated ascending candle history for one instrument and timeframe."""

    symbol: str
    timeframe: Timeframe
    candles: Sequence[Candle]
    provider: str
    fetched_at: datetime

    def __post_init__(self) -> None:
        if not self.symbol:
            raise MarketDataError("A candle series requires a symbol.")
        if not self.candles:
            raise MarketDataError(f"{self.symbol} {self.timeframe.value} has no completed candles.")
        timestamps = [candle.timestamp for candle in self.candles]
        if timestamps != sorted(timestamps):
            raise MarketDataError("Candles must be strictly ascending by timestamp.")
        if len(set(timestamps)) != len(timestamps):
            raise MarketDataError("Candles must not contain duplicate timestamps.")

    @property
    def latest(self) -> Candle:
        return self.candles[-1]


@dataclass(frozen=True)
class MultiTimeframeData:
    """A coherent snapshot used by one market analysis run."""

    symbol: str
    series: Mapping[Timeframe, CandleSeries]
    fetched_at: datetime

    def __post_init__(self) -> None:
        if not self.symbol:
            raise MarketDataError("A multi-timeframe snapshot requires a symbol.")
        if not self.series:
            raise MarketDataError("A multi-timeframe snapshot cannot be empty.")
        mismatches = [
            timeframe.value
            for timeframe, candle_series in self.series.items()
            if candle_series.symbol != self.symbol or candle_series.timeframe != timeframe
        ]
        if mismatches:
            raise MarketDataError(f"Series metadata mismatch: {', '.join(mismatches)}")

    def get(self, timeframe: Timeframe) -> CandleSeries:
        try:
            return self.series[timeframe]
        except KeyError as exc:
            raise MarketDataError(f"Missing {timeframe.value} data for {self.symbol}.") from exc


def normalize_candles(
    raw_candles: Iterable[Mapping[str, object]],
    *,
    symbol: str,
    timeframe: Timeframe,
    provider: str,
    fetched_at: datetime | None = None,
) -> CandleSeries:
    """Normalize raw provider records into a sorted series of completed candles.

    Each raw record must explicitly provide ``completed=True``.  The provider
    adapter is responsible for determining that status from its own API; V2
    will reject ambiguous records rather than make an unsafe assumption.
    """

    candles: list[Candle] = []
    for raw in raw_candles:
        if raw.get("completed") is not True:
            continue
        try:
            timestamp = _parse_timestamp(raw["timestamp"])
            candles.append(
                Candle(
                    timestamp=timestamp,
                    open=float(raw["open"]),
                    high=float(raw["high"]),
                    low=float(raw["low"]),
                    close=float(raw["close"]),
                    volume=float(raw["volume"]) if raw.get("volume") is not None else None,
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise MarketDataError(f"Invalid {provider} candle for {symbol} {timeframe.value}: {raw!r}") from exc

    return CandleSeries(
        symbol=symbol,
        timeframe=timeframe,
        candles=tuple(sorted(candles, key=lambda candle: candle.timestamp)),
        provider=provider,
        fetched_at=fetched_at or datetime.now(UTC),
    )


def _parse_timestamp(value: object) -> datetime:
    if isinstance(value, datetime):
        timestamp = value
    elif isinstance(value, str):
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise MarketDataError("Candle timestamp must be an ISO-8601 string or datetime.")

    if timestamp.tzinfo is None:
        raise MarketDataError("Candle timestamp must include a timezone.")
    return timestamp.astimezone(UTC)
