"""Multi-timeframe trend alignment for V2 market analysis.

This is evidence generation, not a signal generator.  It tells later modules
whether the closed-candle structure across Weekly through 5M is aligned,
mixed, or too incomplete to trust.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from math import isfinite
from typing import Mapping, Sequence

from .market_data import MultiTimeframeData
from .models import Timeframe


class TrendDirection(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"
    INSUFFICIENT_DATA = "insufficient_data"


class AlignmentState(str, Enum):
    ALIGNED_BULLISH = "aligned_bullish"
    ALIGNED_BEARISH = "aligned_bearish"
    MIXED = "mixed"
    INSUFFICIENT_DATA = "insufficient_data"


@dataclass(frozen=True)
class TimeframeTrend:
    timeframe: Timeframe
    direction: TrendDirection
    strength: int
    close: float | None
    fast_ema: float | None
    slow_ema: float | None
    rationale: str


@dataclass(frozen=True)
class MultiTimeframeTrend:
    symbol: str
    state: AlignmentState
    direction: TrendDirection
    alignment_score: int
    assessments: Mapping[Timeframe, TimeframeTrend]
    rationale: Sequence[str]


_TIMEFRAME_WEIGHTS: Mapping[Timeframe, int] = {
    Timeframe.WEEKLY: 25,
    Timeframe.DAILY: 25,
    Timeframe.H4: 20,
    Timeframe.H1: 15,
    Timeframe.M15: 10,
    Timeframe.M5: 5,
}
_FAST_PERIOD = 20
_SLOW_PERIOD = 50


def analyze_multi_timeframe(data: MultiTimeframeData) -> MultiTimeframeTrend:
    """Assess EMA/price trend evidence without producing a trade recommendation."""

    assessments = {
        timeframe: _analyze_timeframe(timeframe, data.get(timeframe).candles)
        for timeframe in data.series
    }
    usable = [
        assessment
        for assessment in assessments.values()
        if assessment.direction not in {TrendDirection.NEUTRAL, TrendDirection.INSUFFICIENT_DATA}
    ]
    if not usable:
        return MultiTimeframeTrend(
            symbol=data.symbol,
            state=AlignmentState.INSUFFICIENT_DATA,
            direction=TrendDirection.INSUFFICIENT_DATA,
            alignment_score=0,
            assessments=assessments,
            rationale=("Güvenilir trend değerlendirmesi için hiçbir zaman diliminde yeterli kapanmış mum geçmişi yok.",),
        )

    bullish_weight = sum(_TIMEFRAME_WEIGHTS[assessment.timeframe] for assessment in usable if assessment.direction == TrendDirection.BULLISH)
    bearish_weight = sum(_TIMEFRAME_WEIGHTS[assessment.timeframe] for assessment in usable if assessment.direction == TrendDirection.BEARISH)
    total_weight = bullish_weight + bearish_weight
    dominant_direction = TrendDirection.BULLISH if bullish_weight >= bearish_weight else TrendDirection.BEARISH
    dominant_weight = max(bullish_weight, bearish_weight)
    score = round(dominant_weight / total_weight * 100)

    if bullish_weight and bearish_weight:
        state = AlignmentState.MIXED
        rationale = (
            f"Zaman dilimleri çelişiyor: yükseliş ağırlığı={bullish_weight}, düşüş ağırlığı={bearish_weight}.",
            "Karar mantığı işlem zorlamak yerine bunu kalite/risk sorunu olarak değerlendirmeli.",
        )
    elif dominant_direction == TrendDirection.BULLISH:
        state = AlignmentState.ALIGNED_BULLISH
        rationale = ("Kullanılabilir tüm zaman dilimleri kapanmış mum EMA/fiyat kanıtlarına göre yükseliş yönünde.",)
    else:
        state = AlignmentState.ALIGNED_BEARISH
        rationale = ("Kullanılabilir tüm zaman dilimleri kapanmış mum EMA/fiyat kanıtlarına göre düşüş yönünde.",)

    return MultiTimeframeTrend(
        symbol=data.symbol,
        state=state,
        direction=dominant_direction,
        alignment_score=score,
        assessments=assessments,
        rationale=rationale,
    )


def _analyze_timeframe(timeframe: Timeframe, candles: Sequence[object]) -> TimeframeTrend:
    try:
        closes = [float(candle.close) for candle in candles]
    except (AttributeError, OverflowError, TypeError, ValueError):
        closes = []
    if closes and not all(isfinite(value) and value > 0 for value in closes):
        return _invalid_timeframe(timeframe, closes[-1] if isfinite(closes[-1]) else None)
    if len(closes) < _SLOW_PERIOD:
        return TimeframeTrend(
            timeframe=timeframe,
            direction=TrendDirection.INSUFFICIENT_DATA,
            strength=0,
            close=closes[-1] if closes else None,
            fast_ema=None,
            slow_ema=None,
            rationale=f"{_SLOW_PERIOD} kapanmış mum gerekir; mevcut mum sayısı {len(closes)}.",
        )

    fast_ema = _ema(closes, _FAST_PERIOD)
    slow_ema = _ema(closes, _SLOW_PERIOD)
    close = closes[-1]
    spread = abs(fast_ema - slow_ema) / close if close else 0
    if not all(isfinite(value) for value in (fast_ema, slow_ema, spread)):
        return _invalid_timeframe(timeframe, close)
    strength = min(100, round(spread * 10_000))

    if fast_ema > slow_ema and close >= fast_ema:
        direction = TrendDirection.BULLISH
        rationale = "Kapanış hızlı EMA üzerinde, hızlı EMA ise yavaş EMA üzerinde."
    elif fast_ema < slow_ema and close <= fast_ema:
        direction = TrendDirection.BEARISH
        rationale = "Kapanış hızlı EMA altında, hızlı EMA ise yavaş EMA altında."
    else:
        direction = TrendDirection.NEUTRAL
        rationale = "EMA ve kapanış yapısı yönsel bir trend oluşturmuyor."

    return TimeframeTrend(
        timeframe=timeframe,
        direction=direction,
        strength=strength,
        close=close,
        fast_ema=fast_ema,
        slow_ema=slow_ema,
        rationale=rationale,
    )


def _invalid_timeframe(timeframe: Timeframe, close: float | None) -> TimeframeTrend:
    return TimeframeTrend(
        timeframe, TrendDirection.INSUFFICIENT_DATA, 0, close, None, None,
        "Yeterli ve geçerli teknik veri bulunamadı.",
    )


def _ema(values: Sequence[float], period: int) -> float:
    value = sum(values[:period]) / period
    multiplier = 2 / (period + 1)
    for price in values[period:]:
        value = price * multiplier + value * (1 - multiplier)
    return value
