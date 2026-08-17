"""Central freshness truth and SQLite restart persistence regressions."""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from market_analyst.app import (
    _apply_data_freshness_gate, _candidate_diagnostic,
    _evaluate_snapshot_freshness, _execution_with_freshness,
    _log_persistence_status, _state_database_path,
)
from market_analyst.assets import get_asset_profile
from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import (
    CandleSeries, MultiTimeframeData, evaluate_freshness,
)
from market_analyst.memory import AnalysisMemory
from market_analyst.models import Candle, Decision, Timeframe
from market_analyst.yfinance_provider import _expected_latest_completed_candle

from test_trade_plan_and_final_ai_review import _candidate


@pytest.mark.parametrize(
    ("now", "latest", "expected", "age", "result"),
    (
        ("2026-08-17T14:52:13+00:00", "2026-08-17T14:30:00+00:00", "2026-08-17T14:40:00+00:00", 1333, "UNAVAILABLE"),
        ("2026-08-17T14:48:53+00:00", "2026-08-17T14:10:00+00:00", "2026-08-17T14:40:00+00:00", 2333, "UNAVAILABLE"),
        ("2026-08-17T14:52:13+00:00", "2026-08-17T14:30:00+00:00", "2026-08-17T14:40:00+00:00", 1333, "RATE_LIMITED"),
        ("2026-08-17T14:52:13+00:00", "2026-08-17T14:30:00+00:00", "2026-08-17T14:40:00+00:00", 1333, "SKIPPED_CIRCUIT"),
    ),
)
def test_stale_cache_can_never_be_fresh_after_failed_refresh(now, latest, expected, age, result):
    evaluation = evaluate_freshness(
        datetime.fromisoformat(latest), datetime.fromisoformat(expected), 900,
        True, result, True, now=datetime.fromisoformat(now),
    )
    assert evaluation.data_fresh is False
    assert evaluation.candle_age_seconds == age
    assert evaluation.refresh_result == result


def test_current_completed_candle_in_cache_is_fresh():
    now = datetime(2026, 8, 17, 14, 48, tzinfo=UTC)
    expected = datetime(2026, 8, 17, 14, 40, tzinfo=UTC)
    evaluation = evaluate_freshness(
        expected, expected, 900, True, "SUCCESS", True, now=now,
    )
    assert evaluation.data_fresh is True
    assert evaluation.candle_age_seconds == 480


def test_closed_market_does_not_age_a_valid_last_completed_candle():
    evaluation = evaluate_freshness(
        datetime(2026, 8, 14, 21, 55, tzinfo=UTC), None, 900,
        False, "NOT_NEEDED", True,
        now=datetime(2026, 8, 16, 12, 0, tzinfo=UTC),
    )
    assert evaluation.data_fresh is True
    assert evaluation.reason == "MARKET_CLOSED_LAST_COMPLETED_VALID"


def test_yahoo_expected_completed_boundaries_use_open_timestamp_convention():
    now = datetime(2026, 8, 17, 14, 48, tzinfo=UTC)
    assert _expected_latest_completed_candle("USD/NOK", Timeframe.M5, now) == datetime(2026, 8, 17, 14, 40, tzinfo=UTC)
    assert _expected_latest_completed_candle("USD/NOK", Timeframe.M15, now) == datetime(2026, 8, 17, 14, 30, tzinfo=UTC)
    assert _expected_latest_completed_candle("USD/NOK", Timeframe.H1, now) == datetime(2026, 8, 17, 13, 0, tzinfo=UTC)
    assert _expected_latest_completed_candle("USD/NOK", Timeframe.H4, now) == datetime(2026, 8, 17, 8, 0, tzinfo=UTC)
    assert _expected_latest_completed_candle("USD/NOK", Timeframe.DAILY, now) == datetime(2026, 8, 14, 0, 0, tzinfo=UTC)
    assert _expected_latest_completed_candle("USD/NOK", Timeframe.WEEKLY, now) == datetime(2026, 8, 10, 0, 0, tzinfo=UTC)


def test_telemetry_execution_and_freshness_gate_share_the_same_false_result():
    now = datetime(2026, 8, 17, 14, 52, 13, tzinfo=UTC)
    latest_by_timeframe = {
        Timeframe.M5: datetime(2026, 8, 17, 14, 30, tzinfo=UTC),
        Timeframe.M15: datetime(2026, 8, 17, 14, 30, tzinfo=UTC),
        Timeframe.H1: datetime(2026, 8, 17, 13, 0, tzinfo=UTC),
    }
    snapshot = _snapshot("USD/NOK", latest_by_timeframe, now)
    provider = _FreshnessProvider(latest_by_timeframe)
    policy = {
        Timeframe.M5: 900, Timeframe.M15: 1800, Timeframe.H1: 7200,
    }
    freshness = _evaluate_snapshot_freshness(
        provider, "USD/NOK", snapshot, policy, now,
    )
    execution = _execution_with_freshness(
        ExecutionQuality(70, None, True, provider="yfinance"), freshness,
    )
    gated = _apply_data_freshness_gate(
        _candidate(Decision.BUY), get_asset_profile("USD/NOK"), provider,
        snapshot, now, freshness,
    )
    diagnostic = _candidate_diagnostic(
        gated, raw_direction="BUY", execution=execution, provider_name="yfinance",
        freshness=freshness["reference"],
    )

    assert freshness["data_fresh"] is False
    assert execution.data_is_fresh is False
    assert gated.decision == Decision.WAIT
    assert diagnostic["data_fresh"] == "false"
    assert int(diagnostic["candle_age_seconds"]) > int(diagnostic["freshness_limit_seconds"])
    assert diagnostic["refresh_result"] == "UNAVAILABLE"


def test_signal_and_realized_records_survive_restart_and_migration(caplog):
    with TemporaryDirectory() as directory:
        path = Path(directory) / "market_analyst.db"
        first = AnalysisMemory(path)
        now = datetime.now(UTC).replace(microsecond=0)
        with closing(sqlite3.connect(first.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO analyses
                (id,created_at,symbol,decision,confidence,regime,setup_quality,payload)
                VALUES('persisted',?,'USD/NOK','BUY',70,'strong_trend','A','{}')""",
                (now.isoformat(),),
            )
            connection.execute(
                """INSERT INTO signal_snapshots
                (analysis_id,horizon,price,max_favorable_excursion,max_adverse_excursion,
                tp1_hit,tp2_hit,sl_hit,outcome)
                VALUES('persisted','4h',100,1,.5,1,0,0,'WIN')"""
            )

        restarted = AnalysisMemory(path)
        rates = tuple(restarted.signal_rate(days, now + timedelta(minutes=1)) for days in (1, 3, 7))
        report = restarted.realized_winrate_report((50,))[0]
        persisted_counts = restarted.persistence_counts()
        with caplog.at_level(logging.INFO, logger="market_analyst"):
            _log_persistence_status(restarted, path)

    assert [rate["actionable"] for rate in rates] == [1, 1, 1]
    assert report["sample_size"] == 1 and report["overall"]["win_rate"] == 100.0
    assert persisted_counts == {"signals_count": 1, "realized_count": 1}
    assert "PERSISTENCE_STATUS | db_path=" in caplog.text
    assert "signals_count=1 | realized_count=1 | persistent=false" in caplog.text


def test_state_database_path_is_independent_of_working_directory():
    original = Path.cwd()
    with TemporaryDirectory() as first, TemporaryDirectory() as second, patch.dict(
        os.environ, {"V2_STATE_DIR": "runtime-state"}, clear=False,
    ):
        try:
            os.chdir(first)
            first_path = _state_database_path()
            os.chdir(second)
            second_path = _state_database_path()
        finally:
            os.chdir(original)
    assert first_path == second_path
    assert first_path.is_absolute()


class _FreshnessProvider:
    def __init__(self, latest_by_timeframe):
        self.latest_by_timeframe = latest_by_timeframe

    def provider_name(self, _symbol):
        return "yfinance"

    def freshness_metadata(self, _symbol, timeframe, _limit, *, freshness_limit_seconds=None):
        expected = {
            Timeframe.M5: datetime(2026, 8, 17, 14, 40, tzinfo=UTC),
            Timeframe.M15: datetime(2026, 8, 17, 14, 30, tzinfo=UTC),
            Timeframe.H1: datetime(2026, 8, 17, 13, 0, tzinfo=UTC),
        }[timeframe]
        return {
            "latest_candle_timestamp": self.latest_by_timeframe[timeframe],
            "expected_latest_completed_candle": expected,
            "freshness_limit_seconds": freshness_limit_seconds,
            "market_open": True,
            "cache_used": True,
            "refresh_attempted": True,
            "refresh_result": "UNAVAILABLE" if timeframe == Timeframe.M5 else "NOT_NEEDED",
            "effective_provider": "yfinance",
        }


def _snapshot(symbol, timestamps, fetched_at):
    series = {}
    for timeframe, timestamp in timestamps.items():
        candle = Candle(timestamp, 100, 101, 99, 100.5)
        series[timeframe] = CandleSeries(symbol, timeframe, (candle,), "yfinance", fetched_at)
    return MultiTimeframeData(symbol, series, fetched_at)
