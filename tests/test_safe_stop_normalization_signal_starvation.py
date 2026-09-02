"""Regression coverage for safe FX stop normalization after starvation audit."""

from __future__ import annotations

import logging

import pytest

from market_analyst.assets import get_asset_profile
from market_analyst.execution_distance import assess_execution_distance
from market_analyst.models import PriceZone, Timeframe
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.trade_plan import LOW_RR_REASON, build_trade_plan


def _zone(
    timeframe: Timeframe, kind: str, lower: float, upper: float,
    label: str,
) -> PriceZone:
    return PriceZone(
        label=label, lower=lower, upper=upper, timeframe=timeframe,
        kind=kind, strength=65, rationale="Üretim logundan regresyon bölgesi.",
    )


def test_gbpjpy_log_candidate_widens_stop_and_preserves_real_rr(caplog):
    reference = 216.33700561523438
    setup_atr = 0.11180839526583304
    entry = _zone(
        Timeframe.M5, "resistance", 216.36086186000279,
        216.3831261771066, "Pivot direnç",
    )
    target = _zone(
        Timeframe.H1, "support", 216.0709701538086,
        216.1270278930664, "Pivot destek",
    )

    with caplog.at_level(logging.INFO):
        idea, validation = build_trade_plan(
            direction=TrendDirection.BEARISH,
            reference_price=reference,
            reference_price_source="M5 kapanmış mum",
            entry_zones=(entry,), target_zones=(target,),
            setup_atr=setup_atr, minimum_rr=1.5,
            audit_symbol="GBP/JPY",
        )

    assert idea is not None and validation.is_valid
    assert validation.stop_distance == pytest.approx(setup_atr)
    assert validation.stop_atr_multiple == pytest.approx(1.00)
    assert validation.tp_rr_values[0] == pytest.approx(1.8780139154014276, rel=1e-6)
    distance = assess_execution_distance(
        "GBP/JPY", get_asset_profile("GBP/JPY"), idea, validation,
        spread=None,
    )
    assert distance.passed is True
    assert "EXECUTION_SAFE_STOP_NORMALIZATION" in caplog.text


def test_gbpcad_log_candidate_stays_blocked_when_widened_stop_breaks_rr(caplog):
    reference = 1.8853199481964111
    setup_atr = 0.0008751449944226904
    entry = _zone(
        Timeframe.M5, "resistance", 1.8855521240404673,
        1.885667844755309, "Kırılmış pivot retest direnci",
    )
    target = _zone(
        Timeframe.H1, "support", 1.8838171320302146,
        1.8843029184000832, "Pivot destek",
    )

    with caplog.at_level(logging.INFO):
        idea, validation = build_trade_plan(
            direction=TrendDirection.BEARISH,
            reference_price=reference,
            reference_price_source="M5 kapanmış mum",
            entry_zones=(entry,), target_zones=(target,),
            setup_atr=setup_atr, minimum_rr=1.5,
            audit_symbol="GBP/CAD",
        )

    assert idea is None
    assert validation.is_valid is False
    assert validation.problems == (LOW_RR_REASON,)
    assert validation.stop_distance == pytest.approx(setup_atr)
    assert validation.stop_atr_multiple == pytest.approx(1.0)
    assert validation.tp_rr_values[0] == pytest.approx(1.162127193561622, rel=1e-6)
    assert "EXECUTION_SAFE_STOP_NORMALIZATION" in caplog.text


def test_safe_stop_normalization_aligns_index_plan_with_strict_floor():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BEARISH,
        reference_price=20_000,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(_zone(Timeframe.M5, "resistance", 20_010, 20_020, "Pivot direnç"),),
        target_zones=(_zone(Timeframe.H1, "support", 19_900, 19_920, "Pivot destek"),),
        setup_atr=50, minimum_rr=1.5,
        audit_symbol="NAS100",
    )

    assert idea is not None and validation.is_valid
    assert idea.invalidation == pytest.approx(20_050)
    assert validation.stop_distance == pytest.approx(50)
    assert validation.stop_atr_multiple == pytest.approx(1.0)


def test_brent_production_candidate_uses_energy_floor_and_recomputes_rr(caplog):
    reference = 95.61000061035156
    setup_atr = 0.3391245025591236
    stop_zone = _zone(
        Timeframe.M15, "support", 95.366, 95.417, "Pivot destek",
    )
    target_zone = _zone(
        Timeframe.H1, "resistance", 96.6868929088974, 96.82, "Pivot direnç",
    )

    with caplog.at_level(logging.INFO):
        idea, validation = build_trade_plan(
            direction=TrendDirection.BULLISH,
            reference_price=reference,
            reference_price_source="5m kapanmış mum",
            entry_zones=(stop_zone,), target_zones=(target_zone,),
            setup_atr=setup_atr, minimum_rr=1.8,
            audit_symbol="BRENT",
        )

    assert idea is not None and validation.is_valid
    assert validation.stop_distance == pytest.approx(setup_atr * 1.10)
    assert validation.stop_atr_multiple == pytest.approx(1.10)
    assert validation.tp_rr_values[0] == pytest.approx(
        (target_zone.lower - reference) / (setup_atr * 1.10)
    )
    assert validation.tp_rr_values[0] >= 1.8
    assert "EXECUTION_SAFE_STOP_NORMALIZATION" in caplog.text


def test_eursek_production_candidate_is_normalized_to_strict_safety_floor(caplog):
    """The 2026-08-31 A+ candidate must not die at the final safety gate."""
    reference = 11.13634967803955
    setup_atr = 0.006112044755663292
    stop_zone = _zone(
        Timeframe.M15, "support", 11.131469617571149,
        11.132930864606585, "Kırılmış pivot retest desteği",
    )
    target_zone = _zone(
        Timeframe.H1, "resistance", 11.146402515683855,
        11.150478206362044, "Pivot direnç",
    )

    with caplog.at_level(logging.INFO):
        idea, validation = build_trade_plan(
            direction=TrendDirection.BULLISH,
            reference_price=reference,
            reference_price_source="M5 kapanmış mum",
            entry_zones=(stop_zone,), target_zones=(target_zone,),
            setup_atr=setup_atr, minimum_rr=1.5,
            audit_symbol="EUR/SEK",
        )

    assert idea is not None and validation.is_valid
    assert validation.stop_distance == pytest.approx(setup_atr)
    assert validation.stop_atr_multiple == pytest.approx(1.0)
    assert validation.tp_rr_values[0] == pytest.approx(1.644758513096512, rel=1e-9)
    assert validation.tp_rr_values[0] >= validation.minimum_rr
    assert "EXECUTION_SAFE_STOP_NORMALIZATION" in caplog.text
