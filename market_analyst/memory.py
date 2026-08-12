"""Local, auditable memory for analysis outcomes; no broker integration."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from pathlib import Path
from contextlib import closing
from uuid import uuid4

from .models import MarketAnalysis


class AnalysisMemory:
    """Stores analysis context and manually-entered outcomes in SQLite."""

    def __init__(self, database_path: str | Path = "market_analyst.db") -> None:
        self.database_path = str(database_path)
        self._initialize()

    def record(self, analysis: MarketAnalysis) -> str:
        analysis_id = str(uuid4())
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO analyses
                (id, created_at, symbol, decision, confidence, regime, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    analysis_id, analysis.created_at.isoformat(), analysis.asset,
                    analysis.decision.value, analysis.confidence, analysis.regime.value,
                    json.dumps(asdict(analysis), default=str),
                ),
            )
        return analysis_id

    def record_outcome(self, analysis_id: str, outcome: str, r_multiple: float | None = None) -> None:
        if outcome not in {"WIN", "LOSS", "BREAKEVEN", "INVALIDATED", "SKIPPED"}:
            raise ValueError("Unsupported manual outcome.")
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            updated = connection.execute(
                "UPDATE analyses SET outcome = ?, r_multiple = ? WHERE id = ?",
                (outcome, r_multiple, analysis_id),
            ).rowcount
        if not updated:
            raise ValueError(f"Unknown analysis id: {analysis_id}")

    def condition_statistics(self, symbol: str, decision: str | None = None) -> dict[str, float | int]:
        query = "SELECT outcome, r_multiple FROM analyses WHERE symbol = ? AND outcome IS NOT NULL"
        params: list[str] = [symbol]
        if decision:
            query += " AND decision = ?"
            params.append(decision)
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(query, params).fetchall()
        resolved = [row for row in rows if row[0] in {"WIN", "LOSS", "BREAKEVEN"}]
        wins = sum(1 for outcome, _ in resolved if outcome == "WIN")
        average_r = sum(value or 0 for _, value in resolved) / len(resolved) if resolved else 0.0
        return {"sample_size": len(resolved), "win_rate": round(wins / len(resolved) * 100, 2) if resolved else 0.0, "average_r": round(average_r, 2)}

    def _initialize(self) -> None:
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS analyses (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, symbol TEXT NOT NULL,
                decision TEXT NOT NULL, confidence INTEGER NOT NULL, regime TEXT NOT NULL,
                payload TEXT NOT NULL, outcome TEXT, r_multiple REAL)"""
            )
