"""Regressions for controlled target throughput and IG M15 repair."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from market_analyst.decision import (
    ConfirmationAssessment, ConfirmationTier, RegimeAdxAssessment,
    TrendPath, TrendPathAssessment, _m5_bypass_eligibility,
)
from market_analyst.ig_provider import IGMarketDataProvider
from market_analyst.market_regime import RegimeAssessment
from market_analyst.market_structure import analyze_market_structure
from market_analyst.models import Candle, MarketRegime, PriceZone, Timeframe
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.price_action import PriceActionAssessment
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.technical_evidence import AdxState, TechnicalAssessment
from market_analyst.trade_plan import LOW_RR_REASON, build_trade_plan
from market_analyst.yfinance_provider import YFinanceProvider


def _zone(label, lower, upper, timeframe, kind, strength=65):
    return PriceZone(
        label, lower, upper, timeframe, kind, strength, "fixture",
    )


def test_isolated_weak_m5_barrier_can_use_immediate_validated_htf_target():
    targets = (
        _zone("M5 mikro direnç", 100.40, 100.55, Timeframe.M5, "resistance"),
        _zone("M15 ana direnç", 102.50, 102.80, Timeframe.M15, "resistance"),
        _zone("H1 direnç", 104.00, 104.40, Timeframe.H1, "resistance"),
    )
    blocked, blocked_validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M15 destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=targets,
        setup_atr=1.0,
        minimum_rr=1.5,
    )
    allowed, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M15 destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=targets,
        setup_atr=1.0,
        minimum_rr=1.5,
        allow_isolated_m5_bypass=True,
    )
    assert blocked is None
    assert blocked_validation.problems == (LOW_RR_REASON,)
    assert allowed is not None and validation.is_valid
    assert allowed.targets[0] == pytest.approx(102.50)
    assert validation.tp_rr_values[0] >= 1.5
    assert any("Zayıf M5 mikro-bölgesi" in note for note in validation.notes)


def test_compact_two_zone_m5_cluster_can_use_immediate_validated_htf_target():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M15 destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("M5 mikro direnç 1", 100.05, 100.10, Timeframe.M5, "resistance", 60),
            _zone("M5 mikro direnç 2", 100.25, 100.30, Timeframe.M5, "resistance", 65),
            _zone("M15 ana direnç", 102.50, 102.80, Timeframe.M15, "resistance", 80),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        allow_isolated_m5_bypass=True,
    )
    assert idea is not None and validation.is_valid
    assert idea.targets[0] == pytest.approx(102.50)
    assert validation.tp_rr_values[0] >= 1.5
    assert any("M5 mikro direnç 1" in note for note in validation.notes)
    assert any("M5 mikro direnç 2" in note for note in validation.notes)


def test_production_near_point_41_atr_two_zone_cluster_is_controlled_bypass():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M15 destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("M5 mikro direnç 1", 100.05, 100.10, Timeframe.M5, "resistance", 60),
            _zone("M5 mikro direnç 2", 100.41, 100.46, Timeframe.M5, "resistance", 65),
            _zone("H1 gerçek direnç", 102.50, 102.80, Timeframe.H1, "resistance", 80),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        allow_isolated_m5_bypass=True,
    )
    assert idea is not None and validation.is_valid
    assert idea.targets[0] == pytest.approx(102.50)
    assert validation.tp_rr_values[0] >= 1.5


@pytest.mark.parametrize(
    "extra_zone",
    [
        _zone("M5 üçüncü direnç", 100.38, 100.43, Timeframe.M5, "resistance", 55),
        _zone("H1 eşlik eden direnç", 100.28, 100.34, Timeframe.H1, "resistance", 80),
    ],
)
def test_micro_cluster_never_skips_third_m5_or_htf_confluence(extra_zone):
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M15 destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("M5 mikro direnç 1", 100.05, 100.10, Timeframe.M5, "resistance", 60),
            _zone("M5 mikro direnç 2", 100.25, 100.30, Timeframe.M5, "resistance", 65),
            extra_zone,
            _zone("M15 ana direnç", 102.50, 102.80, Timeframe.M15, "resistance", 80),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        allow_isolated_m5_bypass=True,
    )
    assert idea is None
    assert validation.problems == (LOW_RR_REASON,)


@pytest.mark.parametrize(
    "blocking_zone",
    [
        _zone("M5 kümeli direnç", 100.50, 100.62, Timeframe.M5, "resistance"),
        _zone("H1 örtüşen direnç", 100.45, 100.70, Timeframe.H1, "resistance"),
    ],
)
def test_m5_bypass_never_skips_cluster_or_higher_timeframe_confluence(
    blocking_zone,
):
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M15 destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("M5 mikro direnç", 100.40, 100.55, Timeframe.M5, "resistance"),
            blocking_zone,
            _zone("M15 ana direnç", 102.50, 102.80, Timeframe.M15, "resistance"),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        allow_isolated_m5_bypass=True,
    )
    assert idea is None
    assert validation.problems == (LOW_RR_REASON,)


def test_decision_authorizes_m5_bypass_only_for_strong_confirmed_momentum():
    # The production NAS100 case had four aligned intraday timeframes,
    # dominant weight 75, opposing weight 0, strong confirmation and ADX 60.
    # Requiring 85 made the controlled path unreachable for that otherwise
    # strict setup.
    trend_path = TrendPathAssessment(TrendPath.STRICT, 100, 75, 0, "fixture")
    confirmation = ConfirmationAssessment(
        ConfirmationTier.STRONG_CONFIRMATION, 7, 0, ("fixture",),
    )
    technical = TechnicalAssessment(
        (), 80, 5, 80, 1.0, 1.0, 31.0, 27.0, 4 / 3,
        AdxState.STRONG_RISING, ("fixture",),
    )
    price_action = PriceActionAssessment(
        (), 70, 5, 70, "discount", ("fixture",),
    )
    eligible = _m5_bypass_eligibility(
        trend_path=trend_path,
        confirmation=confirmation,
        regime=RegimeAssessment(MarketRegime.STRONG_TREND, 80, ("fixture",)),
        technical=technical,
        price_action=price_action,
        direction=TrendDirection.BULLISH,
        adx=RegimeAdxAssessment(12, True, False, "fixture"),
    )
    assert eligible[0] is True

    normal = ConfirmationAssessment(
        ConfirmationTier.NORMAL_CONFIRMATION, 5, 0, ("fixture",),
    )
    blocked = _m5_bypass_eligibility(
        trend_path=trend_path,
        confirmation=normal,
        regime=RegimeAssessment(MarketRegime.STRONG_TREND, 80, ("fixture",)),
        technical=technical,
        price_action=price_action,
        direction=TrendDirection.BULLISH,
        adx=RegimeAdxAssessment(12, True, False, "fixture"),
    )
    assert blocked == (False, "STRONG_CONFIRMATION_REQUIRED")

    insufficient_dominance = _m5_bypass_eligibility(
        trend_path=TrendPathAssessment(
            TrendPath.STRICT, 100, 55, 0, "fixture",
        ),
        confirmation=confirmation,
        regime=RegimeAssessment(MarketRegime.STRONG_TREND, 80, ("fixture",)),
        technical=technical,
        price_action=price_action,
        direction=TrendDirection.BULLISH,
        adx=RegimeAdxAssessment(12, True, False, "fixture"),
    )
    assert insufficient_dominance == (False, "INSUFFICIENT_MTF_DOMINANCE")

    opposing = _m5_bypass_eligibility(
        trend_path=TrendPathAssessment(
            TrendPath.STRICT, 100, 75, 10, "fixture",
        ),
        confirmation=confirmation,
        regime=RegimeAssessment(MarketRegime.STRONG_TREND, 80, ("fixture",)),
        technical=technical,
        price_action=price_action,
        direction=TrendDirection.BULLISH,
        adx=RegimeAdxAssessment(12, True, False, "fixture"),
    )
    assert opposing == (False, "INSUFFICIENT_MTF_DOMINANCE")


def test_pivot_role_reversal_requires_two_closes_and_separate_recent_retest():
    start = datetime(2026, 8, 25, 10, 0, tzinfo=UTC)
    rows = (
        (10.0, 10.5, 9.5, 10.0),
        (10.0, 11.0, 9.8, 10.5),
        (10.5, 12.0, 10.0, 11.0),  # confirmed swing high
        (11.0, 11.2, 9.9, 10.5),
        (10.5, 11.5, 10.2, 11.0),
        (11.0, 13.4, 10.8, 13.0),  # first close beyond pivot zone
        (13.0, 13.6, 12.8, 13.2),  # second close beyond pivot zone
        (13.2, 13.3, 11.9, 12.5),  # separate retest and hold
        (12.5, 13.4, 12.4, 13.0),
        (13.0, 13.6, 12.8, 13.2),
    )
    candles = tuple(
        Candle(start + timedelta(minutes=15 * index), *values)
        for index, values in enumerate(rows)
    )
    analysis = analyze_market_structure(candles, Timeframe.M15)
    reversal = [
        zone for zone in analysis.zones
        if zone.label == "Kırılmış pivot retest desteği"
    ]
    assert reversal
    assert reversal[0].kind == "support"
    assert reversal[0].strength == 75

    without_retest = analyze_market_structure(
        candles[:7] + (
            Candle(start + timedelta(minutes=15 * 7), 13.2, 13.6, 12.7, 13.3),
            Candle(start + timedelta(minutes=15 * 8), 13.3, 13.7, 12.9, 13.4),
        ),
        Timeframe.M15,
    )
    assert not any(
        zone.label == "Kırılmış pivot retest desteği"
        for zone in without_retest.zones
    )


class _UnavailableTD:
    def get_completed_candles(self, *_args, **_kwargs):
        raise RuntimeError("TwelveData must remain disabled in this test")


class _YahooHistory:
    def __init__(self):
        self.calls = []

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        return _completed_candles(timeframe, limit, base=200.0)


def _completed_candles(
    timeframe: Timeframe, count: int, *, base: float = 70.0,
):
    seconds = YFinanceProvider.SECONDS[timeframe]
    now = datetime.now(UTC)
    boundary = (int(now.timestamp()) // seconds) * seconds
    latest = datetime.fromtimestamp(boundary - seconds, UTC)
    return tuple(
        Candle(
            latest - timedelta(seconds=seconds * (count - index - 1)),
            base + index * 0.001,
            base + index * 0.001 + 0.02,
            base + index * 0.001 - 0.02,
            base + index * 0.001 + 0.005,
            10,
        )
        for index in range(count)
    )


def _ig_router(monkeypatch, *, gap=False):
    monkeypatch.setenv("COMMODITY_TWELVEDATA_ENABLED", "false")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("IG_API_KEY", raising=False)
    monkeypatch.delenv("IG_IDENTIFIER", raising=False)
    monkeypatch.delenv("IG_PASSWORD", raising=False)
    directory = TemporaryDirectory()
    ig = IGMarketDataProvider(cache_path=Path(directory.name) / "ig.db")
    values = list(_completed_candles(Timeframe.M5, 783))
    if gap:
        del values[len(values) // 2]
    ig.candle_store.upsert(
        "XAU/USD", Timeframe.M5, values, source="IG_STREAM",
    )
    yahoo = _YahooHistory()
    router = HybridMarketDataProvider(_UnavailableTD(), yahoo, ig)
    router.begin_scan("ig-m15-repair")
    return directory, router, yahoo


def test_empty_ig_m15_uses_exact_persisted_ig_m5_resample(monkeypatch):
    directory, router, yahoo = _ig_router(monkeypatch)
    try:
        candles = router.get_completed_candles(
            "XAU/USD", Timeframe.M15, 260,
            minimum_refresh_seconds=900,
        )
        status = next(
            item for item in router.commodity_data_status()
            if item["symbol"] == "XAU/USD"
        )["timeframes"][Timeframe.M15]
    finally:
        directory.cleanup()
    assert len(candles) == 260
    assert status["provider"] == "ig"
    assert status["source_timeframe"] == Timeframe.M5
    assert status["resampled"] is True
    assert not any(call[1] == Timeframe.M15 for call in yahoo.calls)


def test_gapped_persisted_ig_m5_cannot_be_promoted_to_m15(monkeypatch):
    directory, router, yahoo = _ig_router(monkeypatch, gap=True)
    try:
        candles = router.get_completed_candles(
            "XAU/USD", Timeframe.M15, 260,
            minimum_refresh_seconds=900,
        )
        status = next(
            item for item in router.commodity_data_status()
            if item["symbol"] == "XAU/USD"
        )["timeframes"][Timeframe.M15]
    finally:
        directory.cleanup()
    assert len(candles) == 260
    assert status["provider"] == "yfinance"
    assert any(call[1] == Timeframe.M15 for call in yahoo.calls)


def test_deeper_ig_m5_window_survives_many_partial_session_buckets(monkeypatch):
    monkeypatch.setenv("COMMODITY_TWELVEDATA_ENABLED", "false")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("IG_API_KEY", raising=False)
    monkeypatch.delenv("IG_IDENTIFIER", raising=False)
    monkeypatch.delenv("IG_PASSWORD", raising=False)
    directory = TemporaryDirectory()
    try:
        ig = IGMarketDataProvider(cache_path=Path(directory.name) / "ig.db")
        values = list(_completed_candles(Timeframe.M5, 1100))
        # Remove one M5 bar from 30 different M15 buckets.  The old 783-row
        # query produced fewer than 260 exact buckets; the deeper query does.
        del values[-360::12]
        ig.candle_store.upsert(
            "XAU/USD", Timeframe.M5, values, source="IG_STREAM",
        )
        yahoo = _YahooHistory()
        router = HybridMarketDataProvider(_UnavailableTD(), yahoo, ig)
        router.begin_scan("ig-m15-deeper-repair")
        candles = router.get_completed_candles(
            "XAU/USD", Timeframe.M15, 260,
            minimum_refresh_seconds=900,
        )
        status = next(
            item for item in router.commodity_data_status()
            if item["symbol"] == "XAU/USD"
        )["timeframes"][Timeframe.M15]
    finally:
        directory.cleanup()
    assert len(candles) == 260
    assert status["provider"] == "ig"
    assert status["resampled"] is True
    assert not any(call[1] == Timeframe.M15 for call in yahoo.calls)


def test_single_weak_near_m15_barrier_can_promote_to_first_valid_h1_target():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M15 destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("M15 mikro direnç", 100.20, 100.28, Timeframe.M15, "resistance", 65),
            _zone("H1 gerçek direnç", 102.50, 102.80, Timeframe.H1, "resistance", 80),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        allow_isolated_m5_bypass=True,
    )
    assert idea is not None and validation.is_valid
    assert idea.targets[0] == pytest.approx(102.50)
    assert validation.tp_rr_values[0] >= 1.5
    assert any("M15 mikro-bölgesi" in note for note in validation.notes)


def test_m15_micro_barrier_never_skips_to_another_m15_target():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M15 destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("M15 mikro direnç", 100.20, 100.28, Timeframe.M15, "resistance", 65),
            _zone("M15 uzak direnç", 102.50, 102.80, Timeframe.M15, "resistance", 80),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        allow_isolated_m5_bypass=True,
    )
    assert idea is None
    assert validation.problems == (LOW_RR_REASON,)


def test_intraday_hierarchy_can_authorize_micro_target_bypass_only_with_strong_confirmation():
    trend_path = TrendPathAssessment(
        TrendPath.PULLBACK_CONTINUATION, 50, 50, 50,
        "INTRADAY_H1_M15_HIERARCHY",
    )
    confirmation = ConfirmationAssessment(
        ConfirmationTier.STRONG_CONFIRMATION, 6, 0, ("fixture",),
    )
    technical = TechnicalAssessment(
        (), 80, 5, 80, 1.0, 1.0, 31.0, 27.0, 4 / 3,
        AdxState.STRONG_RISING, ("fixture",),
    )
    price_action = PriceActionAssessment(
        (), 70, 5, 70, "discount", ("fixture",),
    )
    eligible = _m5_bypass_eligibility(
        trend_path=trend_path, confirmation=confirmation,
        regime=RegimeAssessment(MarketRegime.STRONG_TREND, 80, ("fixture",)),
        technical=technical, price_action=price_action,
        direction=TrendDirection.BULLISH,
        adx=RegimeAdxAssessment(12, True, False, "fixture"),
    )
    assert eligible == (
        True, "INTRADAY_HIERARCHY_STRONG_CONFIRMATION_AND_MOMENTUM",
    )

    weak_confirmation = ConfirmationAssessment(
        ConfirmationTier.NORMAL_CONFIRMATION, 5, 0, ("fixture",),
    )
    blocked = _m5_bypass_eligibility(
        trend_path=trend_path, confirmation=weak_confirmation,
        regime=RegimeAssessment(MarketRegime.STRONG_TREND, 80, ("fixture",)),
        technical=technical, price_action=price_action,
        direction=TrendDirection.BULLISH,
        adx=RegimeAdxAssessment(12, True, False, "fixture"),
    )
    assert blocked == (False, "STRONG_CONFIRMATION_REQUIRED")


def test_scalp_mode_keeps_h1_as_context_and_reaches_later_m15_rr():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BEARISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M5 direnç", 100.60, 100.80, Timeframe.M5, "resistance", 65),
        ),
        target_zones=(
            _zone("M5 mikro destek", 99.80, 99.90, Timeframe.M5, "support", 60),
            _zone("H1 ara destek", 99.10, 99.20, Timeframe.H1, "support", 65),
            _zone("M15 scalp destek", 98.20, 98.40, Timeframe.M15, "support", 65),
            _zone("H4 uzak destek", 96.00, 96.40, Timeframe.H4, "support", 65),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        scalp_target_mode=True,
    )
    assert idea is not None and validation.is_valid
    assert idea.target_details[0].source_zone.startswith("M15")
    assert any("SCALP_HTF_SUPPORT_CONTEXT" in note for note in validation.notes)


def test_scalp_mode_does_not_promote_h1_or_h4_to_primary_tp():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M5 destek", 99.20, 99.40, Timeframe.M5, "support", 65),
        ),
        target_zones=(
            _zone("M5 mikro direnç", 100.20, 100.30, Timeframe.M5, "resistance", 60),
            _zone("M15 mikro direnç", 100.70, 100.80, Timeframe.M15, "resistance", 65),
            _zone("H1 uzak direnç", 102.50, 102.80, Timeframe.H1, "resistance", 65),
            _zone("H4 daha uzak direnç", 104.00, 104.50, Timeframe.H4, "resistance", 65),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        scalp_target_mode=True,
    )
    assert idea is None
    assert validation.problems == (LOW_RR_REASON,)


def test_scalp_strong_setup_does_not_promote_h1_barrier_without_valid_m5_m15_target():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M5 destek", 99.10, 99.30, Timeframe.M5, "support", 65),
        ),
        target_zones=(
            _zone("M5 mikro direnç", 100.20, 100.30, Timeframe.M5, "resistance", 60),
            _zone("H1 ilk gerçek direnç", 101.60, 101.80, Timeframe.H1, "resistance", 65),
            _zone("H4 uzak direnç", 103.00, 103.40, Timeframe.H4, "resistance", 65),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        scalp_target_mode=True,
        allow_isolated_m5_bypass=True,
    )
    assert idea is None
    assert validation.problems == (LOW_RR_REASON,)


def test_scalp_strong_setup_still_does_not_promote_far_h4_when_no_m5_m15_rr_target():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M5 destek", 99.10, 99.30, Timeframe.M5, "support", 65),
        ),
        target_zones=(
            _zone("M5 mikro direnç", 100.20, 100.30, Timeframe.M5, "resistance", 60),
            _zone("H1 yakın gerçek direnç", 100.80, 101.00, Timeframe.H1, "resistance", 65),
            _zone("H4 uzak direnç", 103.00, 103.40, Timeframe.H4, "resistance", 65),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        scalp_target_mode=True,
        allow_isolated_m5_bypass=True,
    )
    assert idea is None
    assert validation.problems == (LOW_RR_REASON,)


def test_scalp_strong_setup_can_bypass_near_low_tf_micro_and_keep_htf_as_context(monkeypatch):
    monkeypatch.setenv("SCALP_STRONG_SETUP_MICRO_MAX_DISTANCE_ATR", "1.30")
    idea, validation = build_trade_plan(
        direction=TrendDirection.BEARISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("M5 direnç", 100.60, 100.80, Timeframe.M5, "resistance", 65),
        ),
        target_zones=(
            _zone("M5 mikro destek", 99.70, 99.80, Timeframe.M5, "support", 60),
            _zone("H1 bağlam desteği", 99.30, 99.40, Timeframe.H1, "support", 65),
            _zone("M5 ikinci mikro destek", 98.90, 99.00, Timeframe.M5, "support", 65),
            _zone("M15 scalp hedef", 98.50, 98.60, Timeframe.M15, "support", 65),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        scalp_target_mode=True,
        allow_isolated_m5_bypass=True,
    )
    assert idea is not None and validation.is_valid
    assert idea.target_details[0].source_zone.startswith("M15")
    assert any("SCALP_HTF_SUPPORT_CONTEXT" in note for note in validation.notes)
