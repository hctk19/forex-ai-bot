"""Closed-candle volatility, squeeze, spike, and anomaly evidence."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from statistics import mean, median
from typing import Sequence

from .models import Candle


@dataclass(frozen=True)
class VolatilityAssessment:
    atr: float
    atr_percentile: int
    state: str
    compression: bool
    expansion: bool
    atr_squeeze: bool
    abnormal_spike: bool
    news_spike: bool
    data_anomaly: bool
    quality_score: int
    rationale: Sequence[str]


def analyze_volatility(candles: Sequence[Candle], *, high_impact_news: bool = False, sensitive_asset: bool = False) -> VolatilityAssessment:
    if len(candles) < 60:
        return VolatilityAssessment(0, 0, "unknown", False, False, False, False, False, False, 0, ("Volatilite analizi için en az 60 kapanmış mum gerekir.",))
    if not all(_finite_candle(candle) for candle in candles):
        return VolatilityAssessment(0, 0, "unknown", False, False, False, False, False, True, 0, ("Geçersiz veya sonlu olmayan OHLC verisi nedeniyle volatilite hesaplanamadı.",))
    true_ranges = _true_ranges(candles)
    atr_series = [mean(true_ranges[index - 13:index + 1]) for index in range(13, len(true_ranges))]
    atr = atr_series[-1]
    percentile = round(sum(value <= atr for value in atr_series[-100:]) / len(atr_series[-100:]) * 100)
    recent, baseline = mean(true_ranges[-5:]), median(true_ranges[-60:-5])
    ratio = recent / baseline if baseline else 1
    if not all(isfinite(value) for value in (*true_ranges, *atr_series, atr, recent, baseline, ratio)):
        return VolatilityAssessment(0, 0, "unknown", False, False, False, False, False, True, 0, ("Volatilite hesaplaması sonlu bir sonuç üretmedi.",))
    compression = ratio < .65
    expansion = ratio > 1.6
    squeeze = mean(atr_series[-5:]) < mean(atr_series[-30:-5]) * .7
    last_range = true_ranges[-1]
    threshold = 3.5 if sensitive_asset else 4.5
    abnormal = bool(baseline and last_range > baseline * threshold)
    reversal = abs(candles[-1].close - candles[-2].close) > 0 and abs(candles[-1].close - candles[-2].close) < last_range * .2
    anomaly = abnormal and not high_impact_news and reversal
    news_spike = abnormal and high_impact_news
    state = "compression" if compression else "expansion" if expansion else "normal"
    quality = 20 if anomaly else 45 if news_spike else 60 if expansion else 70 if compression else 80
    rationale = [f"ATR yüzdelik değeri {percentile}; son fiyat aralığı baz seviyenin {ratio:.2f} katı."]
    if squeeze:
        rationale.append("ATR sıkışması düşük volatiliteyi ve kırılım riskini gösteriyor.")
    if abnormal:
        rationale.append("Son kapanmış mumda olağan dışı fiyat aralığı sıçraması var.")
    if news_spike:
        rationale.append("Olağan dışı mum yüksek etkili haberle çakışıyor ve haber sıçraması olarak değerlendiriliyor.")
    if anomaly:
        rationale.append("Habersiz tekil sıçrama/dönüş, olası veri anomalisi veya rollover sıçraması olarak değerlendiriliyor.")
    return VolatilityAssessment(atr, percentile, state, compression, expansion, squeeze, abnormal, news_spike, anomaly, quality, tuple(rationale))


def _true_ranges(candles: Sequence[Candle]) -> list[float]:
    result = [candles[0].high - candles[0].low]
    for prior, current in zip(candles, candles[1:]):
        result.append(max(current.high - current.low, abs(current.high - prior.close), abs(current.low - prior.close)))
    return result


def _finite_candle(candle: Candle) -> bool:
    try:
        return all(isfinite(float(value)) and 0 < float(value) < 1e100 for value in (candle.open, candle.high, candle.low, candle.close))
    except (AttributeError, OverflowError, TypeError, ValueError):
        return False
