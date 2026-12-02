from market_analyst.models import PriceZone, Timeframe
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.trade_plan import LOW_RR_REASON, build_trade_plan


def z(label, lo, hi, tf, kind, strength=65):
    return PriceZone(label, lo, hi, tf, kind, strength, label)


def test_strong_scalp_can_use_bounded_continuation_target_when_only_weak_micro_barriers_exist():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(z("M5 destek", 99.0, 99.3, Timeframe.M5, "support", 75),),
        target_zones=(
            z("Yakın zayıf M5 direnç", 100.25, 100.35, Timeframe.M5, "resistance", 60),
            z("Yakın zayıf M15 direnç", 100.45, 100.55, Timeframe.M15, "resistance", 65),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
        scalp_target_mode=True,
        allow_scalp_continuation_target=True,
    )
    assert validation.is_valid
    assert idea is not None
    assert validation.tp_rr_values[0] >= validation.minimum_rr
    assert idea.target_details[0].source_zone == "M5/M15 trend-continuation projection"
    assert any("SCALP_CONTINUATION_TARGET" in note for note in validation.notes)


def test_continuation_target_does_not_jump_meaningful_low_tf_barrier():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(z("M5 destek", 99.0, 99.3, Timeframe.M5, "support", 75),),
        target_zones=(z("Güçlü M15 direnç", 100.50, 100.70, Timeframe.M15, "resistance", 80),),
        setup_atr=1.0,
        minimum_rr=1.5,
        scalp_target_mode=True,
        allow_scalp_continuation_target=True,
    )
    assert idea is None
    assert not validation.is_valid
    assert validation.problems == (LOW_RR_REASON,)


def test_continuation_target_is_opt_in_and_old_default_stays_structure_only():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(z("M5 destek", 99.0, 99.3, Timeframe.M5, "support", 75),),
        target_zones=(z("Yakın zayıf M5 direnç", 100.25, 100.35, Timeframe.M5, "resistance", 60),),
        setup_atr=1.0,
        minimum_rr=1.5,
        scalp_target_mode=True,
        allow_scalp_continuation_target=False,
    )
    assert idea is None
    assert not validation.is_valid
    assert validation.problems == (LOW_RR_REASON,)


def test_higher_timeframe_only_target_completes_scan_without_publishing_trade():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH, reference_price=100.0,
        reference_price_source="M5 close",
        entry_zones=(z("support", 99, 99.3, Timeframe.M5, "support", 75),),
        target_zones=(z("resistance", 104, 105, Timeframe.H4, "resistance", 85),),
        setup_atr=1., minimum_rr=1.6, scalp_target_mode=True,
        allow_scalp_continuation_target=False,
    )
    assert idea is None and not validation.is_valid
    assert not validation.tp_rr_values
