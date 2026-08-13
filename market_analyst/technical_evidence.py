"""Closed-candle technical evidence; indicators never emit trades directly."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from math import isfinite, sqrt
from statistics import mean
from typing import Sequence

from .models import Candle


class EvidenceDirection(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"
    RISK = "risk"


class AdxState(str, Enum):
    STRONG_RISING = "STRONG_RISING"
    STRONG_FALLING = "STRONG_FALLING"
    STRONG_FLAT = "STRONG_FLAT"
    WEAK_RISING = "WEAK_RISING"
    WEAK_FLAT = "WEAK_FLAT"
    WEAK_FALLING = "WEAK_FALLING"


@dataclass(frozen=True)
class IndicatorEvidence:
    name: str
    value: float
    direction: EvidenceDirection
    strength: int
    rationale: str


@dataclass(frozen=True)
class TechnicalAssessment:
    indicators: Sequence[IndicatorEvidence]
    bullish_score: int
    bearish_score: int
    quality_score: int
    atr: float
    atr_percent: float
    adx: float
    adx_previous: float
    adx_slope: float
    adx_state: AdxState
    rationale: Sequence[str]

    @property
    def dominant_direction(self) -> EvidenceDirection:
        if abs(self.bullish_score - self.bearish_score) < 8:
            return EvidenceDirection.NEUTRAL
        return EvidenceDirection.BULLISH if self.bullish_score > self.bearish_score else EvidenceDirection.BEARISH


def analyze_technical(candles: Sequence[Candle]) -> TechnicalAssessment:
    if len(candles) < 200:
        return _unavailable_assessment(f"EMA200 için 200 kapanmış mum gerekir; mevcut mum sayısı {len(candles)}.")
    if not all(_finite_candle(candle) for candle in candles):
        return _unavailable_assessment("Yeterli ve geçerli teknik veri bulunamadı.")
    closes = [item.close for item in candles]
    highs = [item.high for item in candles]
    lows = [item.low for item in candles]
    ema20, ema50, ema200 = _ema(closes, 20), _ema(closes, 50), _ema(closes, 200)
    rsi = _rsi(closes, 14)
    macd_values = _macd_series(closes)
    macd_line, macd_signal = macd_values[-1]
    prior_histogram = macd_values[-2][0] - macd_values[-2][1]
    histogram = macd_line - macd_signal
    bb_mid = mean(closes[-20:])
    deviation = sqrt(mean((value - bb_mid) ** 2 for value in closes[-20:]))
    bb_upper, bb_lower = bb_mid + deviation * 2, bb_mid - deviation * 2
    atr = _atr(candles, 14)
    atr_percent = atr / closes[-1] * 100 if closes[-1] else 0
    adx_values = _adx_series(candles, 14)
    adx = adx_values[-1] if adx_values else 0.0
    adx_previous = adx_values[-4] if len(adx_values) >= 4 else adx_values[0] if adx_values else 0.0
    adx_slope = (adx - adx_previous) / 3 if len(adx_values) >= 4 else 0.0
    adx_state = _adx_state(adx, adx_slope)
    momentum = (closes[-1] / closes[-11] - 1) * 100 if closes[-11] else 0
    latest = candles[-1]
    candle_range = max(latest.high - latest.low, 1e-12)
    body_ratio = abs(latest.close - latest.open) / candle_range
    upper_wick = (latest.high - max(latest.open, latest.close)) / candle_range
    lower_wick = (min(latest.open, latest.close) - latest.low) / candle_range
    recent_atr = mean(_true_ranges(candles)[-10:])
    baseline_atr = mean(_true_ranges(candles)[-60:-10])
    volatility_ratio = recent_atr / baseline_atr if baseline_atr else 1

    calculated = (
        ema20, ema50, ema200, rsi, macd_line, macd_signal, prior_histogram, histogram,
        bb_mid, deviation, bb_upper, bb_lower, atr, atr_percent, adx, adx_previous,
        adx_slope, momentum, body_ratio, upper_wick, lower_wick, recent_atr,
        baseline_atr, volatility_ratio,
    )
    if not all(isfinite(value) for value in calculated):
        return _unavailable_assessment("Teknik göstergeler sonlu değerlerle hesaplanamadı; veri yetersiz kabul edildi.")

    evidence = [
        _ema_evidence("EMA20", closes[-1], ema20),
        _ema_evidence("EMA50", closes[-1], ema50),
        _ema_evidence("EMA200", closes[-1], ema200),
        _rsi_evidence(rsi),
        _macd_evidence(macd_line, macd_signal, histogram, prior_histogram),
        _bollinger_evidence(closes[-1], bb_lower, bb_mid, bb_upper),
        IndicatorEvidence("ATR14", atr_percent, EvidenceDirection.NEUTRAL, min(100, round(atr_percent * 20)), f"ATR, fiyatın %{atr_percent:.2f} seviyesinde."),
        _adx_evidence(adx, adx_previous, adx_slope, adx_state),
        IndicatorEvidence("Momentum10", momentum, EvidenceDirection.BULLISH if momentum > 0 else EvidenceDirection.BEARISH if momentum < 0 else EvidenceDirection.NEUTRAL, min(100, round(abs(momentum) * 15)), f"On mumluk momentum %{momentum:.2f}."),
        IndicatorEvidence("BodyRatio", body_ratio, EvidenceDirection.BULLISH if latest.close > latest.open else EvidenceDirection.BEARISH if latest.close < latest.open else EvidenceDirection.NEUTRAL, round(body_ratio * 100), f"Gövde/aralık oranı {body_ratio:.2f}; üst/alt fitil oranları {upper_wick:.2f}/{lower_wick:.2f}."),
        IndicatorEvidence("VolatilityRatio", volatility_ratio, EvidenceDirection.RISK if volatility_ratio > 1.8 else EvidenceDirection.NEUTRAL, min(100, round(abs(volatility_ratio - 1) * 70)), f"Son volatilite, baz seviyenin {volatility_ratio:.2f} katı."),
    ]
    directional = [item for item in evidence if item.direction in {EvidenceDirection.BULLISH, EvidenceDirection.BEARISH}]
    bullish = sum(item.strength for item in directional if item.direction == EvidenceDirection.BULLISH)
    bearish = sum(item.strength for item in directional if item.direction == EvidenceDirection.BEARISH)
    divisor = max(1, len(directional))
    bullish_score, bearish_score = min(100, round(bullish / divisor)), min(100, round(bearish / divisor))
    agreement = abs(bullish - bearish) / max(1, bullish + bearish)
    # ADX is deliberately excluded from the generic quality score. Its effect
    # is applied later with the classified market regime.
    quality = min(100, round(55 + agreement * 35))
    rationale = tuple(item.rationale for item in evidence if item.strength >= 35 and item.name != "ADX14")
    return TechnicalAssessment(tuple(evidence), bullish_score, bearish_score, quality, atr, atr_percent, adx, adx_previous, adx_slope, adx_state, rationale)


def _unavailable_assessment(reason: str) -> TechnicalAssessment:
    return TechnicalAssessment((), 0, 0, 0, 0, 0, 0, 0, 0, AdxState.WEAK_FLAT, (reason,))


def _finite_candle(candle: Candle) -> bool:
    try:
        return all(isfinite(float(value)) and 0 < float(value) < 1e100 for value in (candle.open, candle.high, candle.low, candle.close))
    except (AttributeError, OverflowError, TypeError, ValueError):
        return False


def _ema(values: Sequence[float], period: int) -> float:
    value = mean(values[:period])
    multiplier = 2 / (period + 1)
    for price in values[period:]:
        value = price * multiplier + value * (1 - multiplier)
    return value


def _ema_series(values: Sequence[float], period: int) -> list[float]:
    result = [mean(values[:period])] * period
    multiplier = 2 / (period + 1)
    value = result[-1]
    for price in values[period:]:
        value = price * multiplier + value * (1 - multiplier)
        result.append(value)
    return result


def _rsi(values: Sequence[float], period: int) -> float:
    changes = [right - left for left, right in zip(values, values[1:])]
    gains = [max(0, item) for item in changes]
    losses = [max(0, -item) for item in changes]
    average_gain, average_loss = mean(gains[:period]), mean(losses[:period])
    for gain, loss in zip(gains[period:], losses[period:]):
        average_gain = (average_gain * (period - 1) + gain) / period
        average_loss = (average_loss * (period - 1) + loss) / period
    if average_loss == 0:
        return 100.0
    return 100 - 100 / (1 + average_gain / average_loss)


def _macd_series(values: Sequence[float]) -> list[tuple[float, float]]:
    fast, slow = _ema_series(values, 12), _ema_series(values, 26)
    line = [left - right for left, right in zip(fast, slow)]
    signal = _ema_series(line, 9)
    return list(zip(line, signal))


def _true_ranges(candles: Sequence[Candle]) -> list[float]:
    result = [candles[0].high - candles[0].low]
    for prior, current in zip(candles, candles[1:]):
        result.append(max(current.high - current.low, abs(current.high - prior.close), abs(current.low - prior.close)))
    return result


def _atr(candles: Sequence[Candle], period: int) -> float:
    values = _true_ranges(candles)
    value = mean(values[:period])
    for item in values[period:]:
        value = (value * (period - 1) + item) / period
    return value


def _adx(candles: Sequence[Candle], period: int) -> float:
    values = _adx_series(candles, period)
    return values[-1] if values else 0.0


def _adx_series(candles: Sequence[Candle], period: int) -> list[float]:
    tr = _true_ranges(candles)[1:]
    plus_dm, minus_dm = [], []
    for prior, current in zip(candles, candles[1:]):
        up, down = current.high - prior.high, prior.low - current.low
        plus_dm.append(up if up > down and up > 0 else 0)
        minus_dm.append(down if down > up and down > 0 else 0)
    dx = []
    for index in range(period - 1, len(tr)):
        atr_sum = sum(tr[index - period + 1:index + 1])
        plus = 100 * sum(plus_dm[index - period + 1:index + 1]) / atr_sum if atr_sum else 0
        minus = 100 * sum(minus_dm[index - period + 1:index + 1]) / atr_sum if atr_sum else 0
        dx.append(100 * abs(plus - minus) / (plus + minus) if plus + minus else 0)
    if not dx:
        return []
    result = []
    for index in range(len(dx)):
        window = dx[max(0, index - period + 1):index + 1]
        result.append(mean(window))
    return result


def _ema_evidence(name: str, close: float, value: float) -> IndicatorEvidence:
    distance = (close / value - 1) * 100 if value else 0
    direction = EvidenceDirection.BULLISH if distance > 0 else EvidenceDirection.BEARISH if distance < 0 else EvidenceDirection.NEUTRAL
    return IndicatorEvidence(name, value, direction, min(100, round(abs(distance) * 35 + 20)), f"Kapanış {name} değerinin %{abs(distance):.2f} {'üzerinde' if distance > 0 else 'altında'}.")


def _rsi_evidence(value: float) -> IndicatorEvidence:
    direction = EvidenceDirection.BULLISH if value >= 55 else EvidenceDirection.BEARISH if value <= 45 else EvidenceDirection.NEUTRAL
    chase = " Aşırı alım nedeniyle fiyatı kovalama riski yüksek." if value >= 70 else " Aşırı satım nedeniyle fiyatı kovalama riski yüksek." if value <= 30 else ""
    direction_text = {EvidenceDirection.BULLISH: "yükseliş", EvidenceDirection.BEARISH: "düşüş", EvidenceDirection.NEUTRAL: "nötr"}[direction]
    return IndicatorEvidence("RSI14", value, direction, min(100, round(abs(value - 50) * 2)), f"RSI14 {value:.1f}; momentum {direction_text}.{chase}")


def _macd_evidence(line: float, signal: float, histogram: float, prior_histogram: float) -> IndicatorEvidence:
    direction = EvidenceDirection.BULLISH if histogram > 0 else EvidenceDirection.BEARISH if histogram < 0 else EvidenceDirection.NEUTRAL
    rising = histogram > prior_histogram
    return IndicatorEvidence("MACD", histogram, direction, min(100, round(abs(histogram) * 1000 + (20 if rising == (histogram > 0) else 0))), f"MACD çizgi/sinyal değerleri {line:.5f}/{signal:.5f}; histogram {histogram:.5f} seviyesinde ve {'yükseliyor' if rising else 'düşüyor'}.")


def _bollinger_evidence(close: float, lower: float, middle: float, upper: float) -> IndicatorEvidence:
    width = max(upper - lower, 1e-12)
    position = (close - lower) / width
    direction = EvidenceDirection.BULLISH if position > .55 else EvidenceDirection.BEARISH if position < .45 else EvidenceDirection.NEUTRAL
    return IndicatorEvidence("Bollinger20x2", position, direction, min(100, round(abs(position - .5) * 150)), f"Kapanış Bollinger aralığının %{position * 100:.0f} seviyesinde ({lower:.5f}–{upper:.5f}).")


def _adx_state(value: float, slope: float) -> AdxState:
    strong = value >= 25
    if slope > 0.5:
        return AdxState.STRONG_RISING if strong else AdxState.WEAK_RISING
    if slope < -0.5:
        return AdxState.STRONG_FALLING if strong else AdxState.WEAK_FALLING
    return AdxState.STRONG_FLAT if strong else AdxState.WEAK_FLAT


def _adx_evidence(value: float, previous: float, slope: float, state: AdxState) -> IndicatorEvidence:
    strength = min(100, round(value * 2.5))
    rationale = (
        f"ADX14 {value:.1f}; üç mum önce {previous:.1f} "
        f"(eğim {slope:+.2f}/mum, durum {_adx_state_text(state)}). Yönsel kuvvet piyasa rejimiyle birlikte değerlendirilmelidir."
    )
    return IndicatorEvidence("ADX14", value, EvidenceDirection.NEUTRAL, strength, rationale)


def _adx_state_text(state: AdxState) -> str:
    return {
        AdxState.STRONG_RISING: "güçlü ve yükseliyor", AdxState.STRONG_FALLING: "güçlü ancak düşüyor",
        AdxState.STRONG_FLAT: "güçlü ve yatay", AdxState.WEAK_RISING: "zayıf ancak yükseliyor",
        AdxState.WEAK_FLAT: "zayıf ve yatay", AdxState.WEAK_FALLING: "zayıf ve düşüyor",
    }[state]
