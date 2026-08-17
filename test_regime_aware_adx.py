"""Regime-aware ADX evidence and decision integration tests."""

from datetime import UTC, datetime

from market_analyst.context import ContextAssessment
from market_analyst.decision import ExecutionQuality, assess_regime_adx, decide
from market_analyst.market_regime import RegimeAssessment
from market_analyst.market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias
from market_analyst.models import Decision, MarketRegime, PriceZone, Timeframe
from market_analyst.multi_timeframe import AlignmentState, MultiTimeframeTrend, TrendDirection
from market_analyst.price_action import PriceActionAssessment, PriceActionSignal
from market_analyst.technical_evidence import AdxState, EvidenceDirection, TechnicalAssessment


def test_strong_trend_adx_35_rising_is_positive_confirmation():
    result = assess_regime_adx(
        _technical(35, 31, AdxState.STRONG_RISING), _regime(MarketRegime.STRONG_TREND),
    )
    assert result.confirmation
    assert result.adjustment >= 10
    assert "güçlü yönsel kuvveti doğruluyor" in result.rationale


def test_strong_trend_adx_15_flat_is_significant_penalty():
    result = assess_regime_adx(
        _technical(15, 15, AdxState.WEAK_FLAT), _regime(MarketRegime.STRONG_TREND),
    )
    assert result.serious_contradiction
    assert result.adjustment <= -20
    assert "yeterli yönsel kuvvet bulunmuyor" in result.rationale


def test_range_adx_15_is_neutral_not_rejected():
    result = assess_regime_adx(
        _technical(15, 15, AdxState.WEAK_FLAT), _regime(MarketRegime.RANGE),
    )
    assert result.adjustment == 0
    assert not result.serious_contradiction
    assert "negatif kanıt sayılmaz" in result.rationale


def test_breakout_rising_adx_increases_confirmation():
    rising = assess_regime_adx(
        _technical(27, 18, AdxState.STRONG_RISING), _regime(MarketRegime.BREAKOUT),
    )
    assert rising.confirmation
    assert rising.adjustment > 0
    assert "18.0 seviyesinden 27.0 seviyesine yükseldi" in rising.rationale


def test_breakout_falling_adx_reduces_confidence():
    falling = assess_regime_adx(
        _technical(27, 35, AdxState.STRONG_FALLING), _regime(MarketRegime.BREAKOUT),
    )
    assert not falling.confirmation
    assert falling.adjustment < 0
    assert "zayıflıyor" in falling.rationale


def test_compression_low_adx_is_expected_not_automatic_rejection():
    result = assess_regime_adx(
        _technical(14, 14, AdxState.WEAK_FLAT), _regime(MarketRegime.COMPRESSION),
    )
    assert result.adjustment == 0
    assert not result.serious_contradiction
    assert "beklenen" in result.rationale


def test_expansion_rising_adx_with_displacement_is_positive():
    price_action = PriceActionAssessment(
        (PriceActionSignal("displacement", EvidenceDirection.BULLISH, 85, "test"),),
        85, 0, 85, "premium", ("Bullish displacement",),
    )
    result = assess_regime_adx(
        _technical(28, 21, AdxState.STRONG_RISING), _regime(MarketRegime.EXPANSION), price_action,
        setup_direction=TrendDirection.BULLISH,
    )
    assert result.confirmation
    assert result.adjustment >= 10
    assert "birlikte yönsel genişlemeyi doğruluyor" in result.rationale


def test_buy_rising_adx_with_bullish_displacement_gets_joint_confirmation():
    result = assess_regime_adx(
        _technical(28, 21, AdxState.STRONG_RISING), _regime(MarketRegime.EXPANSION),
        _price_action_displacement(EvidenceDirection.BULLISH), setup_direction=TrendDirection.BULLISH,
    )
    assert result.confirmation
    assert result.adjustment == 14
    assert "birlikte yönsel genişlemeyi doğruluyor" in result.rationale


def test_buy_rising_adx_with_bearish_displacement_gets_no_joint_bonus():
    result = assess_regime_adx(
        _technical(28, 21, AdxState.STRONG_RISING), _regime(MarketRegime.EXPANSION),
        _price_action_displacement(EvidenceDirection.BEARISH), setup_direction=TrendDirection.BULLISH,
    )
    assert not result.confirmation
    assert result.adjustment < 0
    assert "kurulum yönünün tersinde" in result.rationale


def test_sell_rising_adx_with_bearish_displacement_gets_joint_confirmation():
    result = assess_regime_adx(
        _technical(28, 21, AdxState.STRONG_RISING), _regime(MarketRegime.EXPANSION),
        _price_action_displacement(EvidenceDirection.BEARISH), setup_direction=TrendDirection.BEARISH,
    )
    assert result.confirmation
    assert result.adjustment == 14
    assert "birlikte yönsel genişlemeyi doğruluyor" in result.rationale


def test_sell_rising_adx_with_bullish_displacement_gets_no_joint_bonus():
    result = assess_regime_adx(
        _technical(28, 21, AdxState.STRONG_RISING), _regime(MarketRegime.EXPANSION),
        _price_action_displacement(EvidenceDirection.BULLISH), setup_direction=TrendDirection.BEARISH,
    )
    assert not result.confirmation
    assert result.adjustment < 0
    assert "kurulum yönünün tersinde" in result.rationale


def test_adx_alone_never_creates_buy_or_sell():
    trend = MultiTimeframeTrend(
        "XAU/USD", AlignmentState.MIXED, TrendDirection.NEUTRAL, 35, {}, ("mixed",),
    )
    structure = MarketStructureAnalysis(
        Timeframe.H1, StructureBias.NEUTRAL, (), (), (), LiquiditySweep.NONE, ("neutral",),
    )
    result = decide(
        symbol="XAU/USD", created_at=datetime.now(UTC), price=100,
        trend=trend, structure=structure, regime=_regime(MarketRegime.BREAKOUT),
        context=ContextAssessment(50, 50, (), (), (), ()),
        execution=ExecutionQuality(90, True, True),
        technical=_technical(40, 30, AdxState.STRONG_RISING),
    )
    assert result.decision in {Decision.WAIT, Decision.NO_TRADE}


def test_trend_adx_quality_reaches_final_decision_without_blanket_filter():
    trend = MultiTimeframeTrend(
        "XAU/USD", AlignmentState.ALIGNED_BULLISH, TrendDirection.BULLISH, 90, {}, ("aligned",),
    )
    structure = MarketStructureAnalysis(
        Timeframe.H1, StructureBias.BULLISH, (), (),
        (
            PriceZone("support", 98.8, 99.3, Timeframe.H1, "support", 80, "test"),
            PriceZone("resistance", 104, 106, Timeframe.H1, "resistance", 80, "test"),
        ),
        LiquiditySweep.NONE, ("bullish",),
    )
    common = dict(
        symbol="XAU/USD", created_at=datetime.now(UTC), price=100,
        trend=trend, structure=structure, regime=_regime(MarketRegime.STRONG_TREND),
        context=ContextAssessment(50, 50, (), (), (), ()),
        execution=ExecutionQuality(90, True, True),
    )
    weak = decide(**common, technical=_technical(15, 15, AdxState.WEAK_FLAT, quality=65))
    strong = decide(**common, technical=_technical(35, 31, AdxState.STRONG_RISING, quality=65))
    assert weak.decision == Decision.WAIT
    assert "yeterli yönsel kuvvet bulunmuyor" in weak.summary
    assert strong.decision == Decision.BUY


def _technical(adx, previous, state, quality=65):
    return TechnicalAssessment(
        (), 60, 10, quality, 1.0, 1.0, adx, previous,
        (adx - previous) / 3, state, (),
    )


def _price_action_displacement(direction):
    return PriceActionAssessment(
        (PriceActionSignal("displacement", direction, 85, "test"),),
        85 if direction == EvidenceDirection.BULLISH else 0,
        85 if direction == EvidenceDirection.BEARISH else 0,
        85, "premium", ("Displacement testi",),
    )


def _regime(regime):
    return RegimeAssessment(regime, 75, ("test regime",))
