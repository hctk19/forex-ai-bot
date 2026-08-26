"""Regressions for execution freshness, target routing and TP1 RR truth."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from market_analyst.app import _evaluate_snapshot_freshness, _log_signal_gate_audit
from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import (
    CandleSeries, MultiTimeframeData, evaluate_freshness,
)
from market_analyst.models import (
    Candle, MarketRegime, PriceZone, Timeframe, TradePlanValidation,
)
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.trade_plan import build_trade_plan


def _zone(label, lower, upper, timeframe, kind, strength=65):
    return PriceZone(label, lower, upper, timeframe, kind, strength, "fixture")


def test_resampled_open_timestamp_uses_completed_close_age():
    now = datetime(2026, 8, 26, 12, 48, 14, tzinfo=UTC)
    latest_open = datetime(2026, 8, 26, 12, 15, tzinfo=UTC)
    expected_open = datetime(2026, 8, 26, 12, 30, tzinfo=UTC)

    legacy = evaluate_freshness(
        latest_open, expected_open, 1800, True, now=now,
    )
    corrected = evaluate_freshness(
        latest_open, expected_open, 1800, True, now=now,
        candle_duration_seconds=900,
    )

    assert legacy.data_fresh is False
    assert corrected.data_fresh is True
    assert corrected.latest_completed_candle == latest_open
    assert corrected.candle_age_seconds == pytest.approx(1094.0)


def test_router_and_app_preserve_authoritative_resampled_close_age():
    now = datetime(2026, 8, 26, 12, 48, 14, tzinfo=UTC)
    latest = datetime(2026, 8, 26, 12, 15, tzinfo=UTC)
    twelve, yahoo, ig = Mock(), Mock(), Mock(configured=True)
    ig.freshness_metadata.return_value = {}
    router = HybridMarketDataProvider(twelve, yahoo, ig)
    router._effective_sources[("NATGAS", Timeframe.M15)] = "ig"
    router._derived_series[("NATGAS", Timeframe.M15)] = (
        Candle(latest, 2.87, 2.89, 2.86, 2.88),
    )
    clock = Mock(wraps=datetime)
    clock.now.return_value = now
    with patch("market_analyst.provider_router._market_data.datetime", clock):
        metadata = router.freshness_metadata(
            "NATGAS", Timeframe.M15, 260, freshness_limit_seconds=1800,
        )

    assert metadata["authoritative_data_fresh"] is True
    assert metadata["candle_age_seconds"] == pytest.approx(1094.0)

    timestamps = {
        Timeframe.M5: datetime(2026, 8, 26, 12, 35, tzinfo=UTC),
        Timeframe.M15: latest,
        Timeframe.H1: datetime(2026, 8, 26, 11, 0, tzinfo=UTC),
    }
    snapshot = MultiTimeframeData(
        "NATGAS",
        {
            timeframe: CandleSeries(
                "NATGAS", timeframe,
                (Candle(timestamp, 2.8, 2.9, 2.7, 2.85),), "ig", now,
            )
            for timeframe, timestamp in timestamps.items()
        },
        now,
    )

    class _Provider:
        def freshness_metadata(
            self, _symbol, timeframe, _limit, *, freshness_limit_seconds=None,
        ):
            age = {
                Timeframe.M5: 494.0,
                Timeframe.M15: 1094.0,
                Timeframe.H1: 2894.0,
            }[timeframe]
            return {
                "authoritative_data_fresh": True,
                "latest_candle_timestamp": timestamps[timeframe],
                "expected_latest_completed_candle": timestamps[timeframe],
                "candle_age_seconds": age,
                "freshness_limit_seconds": freshness_limit_seconds,
                "market_open": True,
                "refresh_result": "TEST",
                "freshness_reason": "FRESH",
            }

    combined = _evaluate_snapshot_freshness(
        _Provider(), "NATGAS", snapshot,
        {Timeframe.M5: 900, Timeframe.M15: 1800, Timeframe.H1: 7200},
        now,
    )
    assert combined["data_fresh"] is True
    assert combined["evaluations"][Timeframe.M15].candle_age_seconds == 1094.0


def test_confirmed_breakout_retest_removes_only_matching_old_pivot():
    old_pivot = _zone(
        "Pivot direnç", 100.40, 100.55, Timeframe.M15, "resistance",
    )
    confirmed_retest = _zone(
        "Kırılmış pivot retest desteği", 100.40, 100.55,
        Timeframe.M15, "support", 75,
    )
    next_target = _zone(
        "Pivot direnç", 102.50, 102.80, Timeframe.H1, "resistance", 70,
    )
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("Pivot destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(old_pivot, confirmed_retest, next_target),
        setup_atr=1.0,
        minimum_rr=1.5,
    )

    assert idea is not None and validation.is_valid
    assert idea.targets[0] == pytest.approx(102.50)
    assert validation.tp_rr_values[0] >= validation.minimum_rr


def test_unconfirmed_near_pivot_is_never_skipped():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BULLISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("Pivot destek", 98.80, 99.30, Timeframe.M15, "support", 80),
        ),
        target_zones=(
            _zone("Pivot direnç", 100.40, 100.55, Timeframe.M15, "resistance"),
            _zone("Pivot direnç", 102.50, 102.80, Timeframe.H1, "resistance"),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
    )

    assert idea is None
    assert validation.tp_rr_values[0] < validation.minimum_rr


def test_confirmed_breakout_retest_target_routing_is_symmetric_for_sell():
    idea, validation = build_trade_plan(
        direction=TrendDirection.BEARISH,
        reference_price=100.0,
        reference_price_source="M5 kapanmış mum",
        entry_zones=(
            _zone("Pivot direnç", 100.70, 101.20, Timeframe.M15, "resistance", 80),
        ),
        target_zones=(
            _zone("Pivot destek", 99.45, 99.60, Timeframe.M15, "support"),
            _zone(
                "Kırılmış pivot retest direnci", 99.45, 99.60,
                Timeframe.M15, "resistance", 75,
            ),
            _zone("Pivot destek", 97.20, 97.50, Timeframe.H1, "support", 70),
        ),
        setup_atr=1.0,
        minimum_rr=1.5,
    )

    assert idea is not None and validation.is_valid
    assert idea.targets[0] == pytest.approx(97.50)


def test_rr_gate_audit_reports_tp1_not_farthest_target(caplog):
    validation = TradePlanValidation(
        False, 0.59538, "M5 kapanmış mum", 0.00031,
        0.000171, 0.55, 0.03, 1.5, (1.56, 2.18, 3.62),
        ("EXECUTION_DISTANCE: fixture",), (),
    )
    analysis = SimpleNamespace(
        asset="NZD/USD", review_context={}, trade_plan_validation=validation,
        regime=MarketRegime.WEAK_TREND,
    )
    execution = ExecutionQuality(70, None, True)

    with caplog.at_level(logging.INFO, logger="market_analyst"):
        _log_signal_gate_audit(
            analysis, "SELL", {"reason": "fixture"},
            {"min_rr": "PASS"}, execution,
        )

    rr_line = next(
        line for line in caplog.messages if "gate=MIN_RR" in line
    )
    assert "actual=1.56" in rr_line
    assert "actual=3.62" not in rr_line
