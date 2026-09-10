"""Calibration utilities for live journal and offline backtest results."""
from __future__ import annotations
from pathlib import Path
from typing import Any, Mapping, Sequence
import csv
import json
from research_engine import confidence_calibration, grouped_expectancy, threshold_sweep, expectancy


def load_journal(path: str | Path) -> list[dict[str, Any]]:
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        return [dict(r) for r in csv.DictReader(handle)]


def build_calibration_report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "overall": expectancy(rows),
        "confidence": confidence_calibration(rows),
        "quality": grouped_expectancy(rows, ("quality",)),
        "asset_class": grouped_expectancy(rows, ("asset_class",)),
        "regime": grouped_expectancy(rows, ("regime",)),
        "asset_regime": grouped_expectancy(rows, ("asset_class", "regime")),
        "confidence_thresholds": threshold_sweep(rows, field="confidence"),
    }


def save_calibration_report(rows: Sequence[Mapping[str, Any]], path: str | Path = "calibration_report.json") -> Path:
    dest = Path(path)
    dest.write_text(json.dumps(build_calibration_report(rows), ensure_ascii=False, indent=2), encoding="utf-8")
    return dest
