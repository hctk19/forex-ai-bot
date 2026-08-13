"""Realized post-signal win-rate observability tests."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from market_analyst.app import _log_realized_winrates
from market_analyst.memory import AnalysisMemory


def test_50_100_200_realized_winrates_and_quality_warning(caplog):
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        memory = AnalysisMemory(Path(directory) / "memory.db")
        start = datetime(2026, 1, 1, tzinfo=UTC)
        with closing(sqlite3.connect(memory.database_path)) as connection, connection:
            for index in range(200):
                quality = "A+" if index % 2 == 0 else "A"
                quality_ordinal = index // 2
                if quality == "A+":
                    outcome = "LOSS" if quality_ordinal % 4 == 0 else "WIN"
                else:
                    outcome = "WIN" if quality_ordinal % 2 == 0 else "LOSS"
                analysis_id = f"analysis-{index:03d}"
                connection.execute(
                    """INSERT INTO analyses
                    (id,created_at,symbol,decision,confidence,regime,setup_quality,payload)
                    VALUES(?,?,?,?,?,?,?,?)""",
                    (analysis_id, (start + timedelta(hours=index)).isoformat(), "XAU/USD", "BUY", 80, "strong_trend", quality, "{}"),
                )
                connection.execute(
                    """INSERT INTO signal_snapshots
                    (analysis_id,horizon,price,max_favorable_excursion,max_adverse_excursion,tp1_hit,tp2_hit,sl_hit,outcome)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (analysis_id, "4h", 100, 1, .5, int(outcome == "WIN"), 0, int(outcome == "LOSS"), outcome),
                )

        reports = memory.realized_winrate_report()
        assert [report["window"] for report in reports] == [50, 100, 200]
        assert [report["sample_size"] for report in reports] == [50, 100, 200]
        assert [report["overall"]["win_rate"] for report in reports] == [62.0, 63.0, 62.5]
        assert [report["A+"]["win_rate"] for report in reports] == [76.0, 76.0, 75.0]
        assert [report["A"]["win_rate"] for report in reports] == [48.0, 50.0, 50.0]
        assert [report["warnings"] for report in reports] == [("A",), ("A",), ("A",)]

        with caplog.at_level(logging.INFO, logger="market_analyst"):
            _log_realized_winrates(memory)

    info = [record.message for record in caplog.records if record.message.startswith("REALIZED_WINRATE |")]
    warnings = [record.message for record in caplog.records if record.message.startswith("REALIZED_WINRATE_WARNING")]
    assert len(info) == 3
    assert "window=50" in info[0] and "A_plus=76.00% (19/25)" in info[0]
    assert len(warnings) == 3
    assert all("segment=A" in message and "threshold=60.00%" in message for message in warnings)


def test_unresolved_and_early_horizons_do_not_enter_realized_report():
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        memory = AnalysisMemory(Path(directory) / "memory.db")
        with closing(sqlite3.connect(memory.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO analyses
                (id,created_at,symbol,decision,confidence,regime,setup_quality,payload)
                VALUES('early',?,'XAU/USD','BUY',80,'trend','A+','{}')""",
                (datetime.now(UTC).isoformat(),),
            )
            connection.execute(
                """INSERT INTO signal_snapshots
                (analysis_id,horizon,price,max_favorable_excursion,max_adverse_excursion,tp1_hit,tp2_hit,sl_hit,outcome)
                VALUES('early','1h',100,1,.5,1,0,0,'WIN')"""
            )
        report = memory.realized_winrate_report((50,))[0]
    assert report["sample_size"] == 0
    assert report["overall"]["win_rate"] is None
    assert report["warnings"] == ()
