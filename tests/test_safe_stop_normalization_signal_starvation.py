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
    assert validation.stop_distance == pytest.approx(setup_atr * 0.80)
    assert validation.stop_atr_multiple == pytest.approx(0.80)
    assert validation.tp_rr_values[0] == pytest.approx(2.3475173942517844, rel=1e-6)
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
    assert validation.stop_distance == pytest.approx(0.0008)
    assert validation.tp_rr_values[0] == pytest.approx(1.271287245409869, rel=1e-6)
    assert "EXECUTION_SAFE_STOP_NORMALIZATION" in caplog.text


def test_safe_stop_normalization_never_changes_non_fx_plan():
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
    assert idea.invalidation == pytest.approx(20_030)
    assert validation.stop_distance == pytest.approx(30)
