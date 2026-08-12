"""Context-aware closed-candle price-action and smart-money evidence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from .market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias
from .models import Candle
from .technical_evidence import EvidenceDirection


@dataclass(frozen=True)
class PriceActionSignal:
    kind: str
    direction: EvidenceDirection
    strength: int
    rationale: str


@dataclass(frozen=True)
class PriceActionAssessment:
    signals: Sequence[PriceActionSignal]
    bullish_score: int
    bearish_score: int
    confirmation_score: int
    premium_discount: str
    rationale: Sequence[str]


def analyze_price_action(candles: Sequence[Candle], structure: MarketStructureAnalysis, atr: float) -> PriceActionAssessment:
    if len(candles) < 25:
        return PriceActionAssessment((), 0, 0, 0, "unknown", ("Fiyat hareketi kanıtları için en az 25 kapanmış mum gerekir.",))
    latest, prior = candles[-1], candles[-2]
    lookback = candles[-21:-1]
    prior_high, prior_low = max(item.high for item in lookback), min(item.low for item in lookback)
    total_range = max(prior_high - prior_low, 1e-12)
    midpoint = prior_low + total_range / 2
    zone = "discount" if latest.close < midpoint else "premium"
    signals: list[PriceActionSignal] = []
    if latest.close > prior_high:
        kind = "CHOCH" if structure.bias == StructureBias.BEARISH else "BOS"
        signals.append(PriceActionSignal(kind, EvidenceDirection.BULLISH, 80, f"Yükseliş yönlü {kind}: kapanış teyitli 20 mumluk tepeyi kırdı."))
    elif latest.close < prior_low:
        kind = "CHOCH" if structure.bias == StructureBias.BULLISH else "BOS"
        signals.append(PriceActionSignal(kind, EvidenceDirection.BEARISH, 80, f"Düşüş yönlü {kind}: kapanış teyitli 20 mumluk dibi kırdı."))
    body = abs(latest.close - latest.open)
    candle_range = max(latest.high - latest.low, 1e-12)
    if atr and body >= atr * 1.3 and body / candle_range >= .65:
        direction = EvidenceDirection.BULLISH if latest.close > latest.open else EvidenceDirection.BEARISH
        direction_text = "Yükseliş yönlü" if direction == EvidenceDirection.BULLISH else "Düşüş yönlü"
        signals.append(PriceActionSignal("displacement", direction, min(95, round(body / atr * 45)), f"{direction_text} displacement, %{body / candle_range * 100:.0f} gövde/aralık oranıyla kapandı."))
    if latest.high > prior_high and latest.close < prior_high:
        signals.append(PriceActionSignal("false_breakout", EvidenceDirection.BEARISH, 75, "Alış tarafı kırılımı başarısız oldu ve fiyat yeniden aralık içinde kapandı."))
    if latest.low < prior_low and latest.close > prior_low:
        signals.append(PriceActionSignal("false_breakout", EvidenceDirection.BULLISH, 75, "Satış tarafı kırılımı başarısız oldu ve fiyat yeniden aralık içinde kapandı."))
    if structure.liquidity_sweep == LiquiditySweep.BULLISH:
        signals.append(PriceActionSignal("liquidity_sweep", EvidenceDirection.BULLISH, 75, "Satış tarafı likiditesi süpürüldü ve geri kazanım kapanışı oluştu."))
    elif structure.liquidity_sweep == LiquiditySweep.BEARISH:
        signals.append(PriceActionSignal("liquidity_sweep", EvidenceDirection.BEARISH, 75, "Alış tarafı likiditesi süpürüldü ve reddedilme kapanışı oluştu."))
    third = candles[-3]
    if third.high < latest.low:
        signals.append(PriceActionSignal("fair_value_gap", EvidenceDirection.BULLISH, 60, "Birinci mum tepesi ile üçüncü mum dibi arasında üç mumluk yükseliş FVG alanı bulunuyor."))
    elif third.low > latest.high:
        signals.append(PriceActionSignal("fair_value_gap", EvidenceDirection.BEARISH, 60, "Birinci mum dibi ile üçüncü mum tepesi arasında üç mumluk düşüş FVG alanı bulunuyor."))
    upper_wick = latest.high - max(latest.open, latest.close)
    lower_wick = min(latest.open, latest.close) - latest.low
    if upper_wick / candle_range >= .55:
        signals.append(PriceActionSignal("rejection_wick", EvidenceDirection.BEARISH, round(upper_wick / candle_range * 100), "Uzun üst reddedilme fitili arz tepkisini gösteriyor."))
    if lower_wick / candle_range >= .55:
        signals.append(PriceActionSignal("rejection_wick", EvidenceDirection.BULLISH, round(lower_wick / candle_range * 100), "Uzun alt reddedilme fitili talep tepkisini gösteriyor."))
    if prior.close > prior_high and latest.low <= prior_high <= latest.close:
        signals.append(PriceActionSignal("breakout_retest", EvidenceDirection.BULLISH, 85, "Yükseliş kırılım seviyesi yeniden test edildi ve korundu."))
    if prior.close < prior_low and latest.high >= prior_low >= latest.close:
        signals.append(PriceActionSignal("breakout_retest", EvidenceDirection.BEARISH, 85, "Düşüş kırılım seviyesi yeniden test edildi ve korundu."))
    recent_bodies = [abs(item.close - item.open) for item in candles[-5:]]
    baseline_body = sum(abs(item.close - item.open) for item in candles[-25:-5]) / 20
    if baseline_body:
        ratio = sum(recent_bodies) / 5 / baseline_body
        direction = EvidenceDirection.BULLISH if candles[-1].close > candles[-5].open else EvidenceDirection.BEARISH
        signals.append(PriceActionSignal("impulsive_move" if ratio > 1.4 else "corrective_move", direction, min(90, round(ratio * 45)), f"Son hareket, baz mum gövdesinin {ratio:.2f} katıyla {'dürtüsel' if ratio > 1.4 else 'düzeltici'} nitelikte."))
    bullish = sum(item.strength for item in signals if item.direction == EvidenceDirection.BULLISH)
    bearish = sum(item.strength for item in signals if item.direction == EvidenceDirection.BEARISH)
    total = max(1, len(signals))
    confirmation = min(100, round(max(bullish, bearish) / total))
    return PriceActionAssessment(tuple(signals), min(100, round(bullish / total)), min(100, round(bearish / total)), confirmation, zone, tuple(item.rationale for item in signals))
