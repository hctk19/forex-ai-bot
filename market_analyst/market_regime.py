"""Conservative market-regime classification for the V2 analyst."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Sequence

from .market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias
from .models import Candle, MarketRegime
from .multi_timeframe import AlignmentState, MultiTimeframeTrend, TrendDirection


@dataclass(frozen=True)
class RegimeAssessment:
    regime: MarketRegime
    confidence: int
    rationale: Sequence[str]


def classify_market_regime(
    candles: Sequence[Candle],
    trend: MultiTimeframeTrend,
    structure: MarketStructureAnalysis,
    *,
    high_impact_news_window: bool = False,
) -> RegimeAssessment:
    """Classify market behaviour without inventing certainty from sparse data.

    The high-impact-news gate intentionally takes precedence.  A technically
    trending market is still ``NEWS_DRIVEN`` when an imminent release can make
    normal technical behaviour unreliable.
    """

    if high_impact_news_window:
        return RegimeAssessment(
            regime=MarketRegime.NEWS_DRIVEN,
            confidence=90,
            rationale=("Yüksek etkili bir veri tanımlanan risk penceresinde.", "Teknik kurulumlar haber sonrasında ayrıca teyit edilmelidir."),
        )
    if len(candles) < 30:
        return RegimeAssessment(
            regime=MarketRegime.UNKNOWN,
            confidence=0,
            rationale=("Volatilite rejimi analizi için en az 30 kapanmış mum gerekir.",),
        )
    try:
        finite_prices = all(
            isfinite(float(value)) and 0 < float(value) < 1e100
            for candle in candles for value in (candle.open, candle.high, candle.low, candle.close)
        )
    except (AttributeError, OverflowError, TypeError, ValueError):
        finite_prices = False
    if not finite_prices:
        return RegimeAssessment(
            MarketRegime.UNKNOWN, 0,
            ("Yeterli ve geçerli teknik veri bulunamadığı için piyasa rejimi sınıflandırılamadı.",),
        )

    ranges = [candle.high - candle.low for candle in candles]
    baseline_range = sum(ranges[-30:-5]) / 25
    recent_range = sum(ranges[-5:]) / 5
    last = candles[-1]
    prior_high = max(candle.high for candle in candles[-21:-1])
    prior_low = min(candle.low for candle in candles[-21:-1])

    if structure.liquidity_sweep != LiquiditySweep.NONE and trend.state == AlignmentState.MIXED:
        return RegimeAssessment(
            regime=MarketRegime.MANIPULATION,
            confidence=70,
            rationale=("Üst zaman dilimleri çelişirken likidite süpürmesi oluştu.", "Hareket yönsel kabul edilmeden önce teyitli yapı değişimi beklenmeli."),
        )
    if recent_range < baseline_range * 0.65:
        return RegimeAssessment(
            regime=MarketRegime.COMPRESSION,
            confidence=_ratio_confidence(baseline_range, recent_range),
            rationale=("Son volatilite 30 mumluk baz seviyenin belirgin biçimde altında.", "Erken kırılım, kapanış ve retest gerçekleşene kadar teyitsiz kabul edilmeli."),
        )
    if last.close > prior_high or last.close < prior_low:
        return RegimeAssessment(
            regime=MarketRegime.BREAKOUT,
            confidence=75,
            rationale=("Son kapanış önceki 20 mumluk aralığın dışında.", "Devam hareketi veya retest gerekir; kırılım otomatik olarak işlem anlamına gelmez."),
        )
    if recent_range > baseline_range * 1.6:
        return RegimeAssessment(
            regime=MarketRegime.EXPANSION,
            confidence=_ratio_confidence(recent_range, baseline_range),
            rationale=("Son volatilite 30 mumluk baz seviyenin belirgin biçimde üzerinde.", "Uygulama ve sahte kırılım riski yüksek."),
        )
    if _is_aligned_structure(trend, structure):
        return RegimeAssessment(
            regime=MarketRegime.STRONG_TREND,
            confidence=min(95, max(70, trend.alignment_score)),
            rationale=("Çoklu zaman dilimi trendi ile teyitli swing yapısı aynı yönü gösteriyor.",),
        )
    if trend.direction in {TrendDirection.BULLISH, TrendDirection.BEARISH}:
        return RegimeAssessment(
            regime=MarketRegime.WEAK_TREND,
            confidence=min(69, max(45, trend.alignment_score)),
            rationale=("Yönsel trend kanıtı var ancak swing yapısı tam uyumlu değil.",),
        )
    if structure.bias == StructureBias.NEUTRAL:
        return RegimeAssessment(
            regime=MarketRegime.RANGE,
            confidence=60,
            rationale=("Çoklu zaman dilimi trendi ve swing yapısı yönsel avantaj oluşturmadı.",),
        )
    return RegimeAssessment(
        regime=MarketRegime.UNKNOWN,
        confidence=25,
        rationale=("Mevcut teknik kanıtlar güvenilir bir rejim sınıflandırması için yeterli değil.",),
    )


def _is_aligned_structure(trend: MultiTimeframeTrend, structure: MarketStructureAnalysis) -> bool:
    return (
        (trend.state == AlignmentState.ALIGNED_BULLISH and structure.bias == StructureBias.BULLISH)
        or (trend.state == AlignmentState.ALIGNED_BEARISH and structure.bias == StructureBias.BEARISH)
    )


def _ratio_confidence(numerator: float, denominator: float) -> int:
    if denominator <= 0:
        return 0
    return min(95, max(0, round(abs(numerator / denominator - 1) * 100)))
