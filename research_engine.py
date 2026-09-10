"""Performance research: expectancy, calibration, segment and threshold sweeps."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
import csv
import json
import math


def _float(v: Any) -> float | None:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def infer_asset_class(symbol: str) -> str:
    s = str(symbol or "").upper().replace(" ", "")
    if s in {"XAU/USD", "XAUUSD", "XAG/USD", "XAGUSD"}:
        return "METAL"
    if s in {"WTI", "USOIL", "BRENT", "UKOIL", "NATGAS"}:
        return "ENERGY"
    if s in {"GER40", "US30", "NAS100", "SPX500", "UK100", "JPN225", "FRA40", "EU50", "AUS200", "HK50"}:
        return "INDEX"
    if "/" in s and len(s.replace("/", "")) == 6:
        return "FX"
    return "UNKNOWN"


def _norm_outcome(row: Mapping[str, Any]) -> str:
    for key in ("outcome", "nihai_sonuc", "result"):
        value = str(row.get(key) or "").upper().strip()
        if value in {"TP", "SL", "AMBIGUOUS", "NOT_TRIGGERED", "EXPIRED"}:
            return value
    return "UNKNOWN"


def _r_value(row: Mapping[str, Any]) -> float | None:
    for key in ("r_multiple", "r_katsayisi"):
        value = _float(row.get(key))
        if value is not None:
            return value
    outcome = _norm_outcome(row)
    rr = _float(row.get("rr_tp1")) or _float(row.get("rr"))
    if outcome == "TP":
        return rr
    if outcome == "SL":
        return -1.0
    return None


def load_rows(path: str | Path) -> list[dict[str, Any]]:
    with Path(path).open(newline="", encoding="utf-8-sig") as handle:
        return [dict(r) for r in csv.DictReader(handle)]


def expectancy(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    resolved = [r for r in rows if _norm_outcome(r) in {"TP", "SL"}]
    wins = sum(_norm_outcome(r) == "TP" for r in resolved)
    values = [v for r in resolved if (v := _r_value(r)) is not None]
    return {
        "trades": len(resolved),
        "wins": wins,
        "losses": len(resolved) - wins,
        "winrate": wins / len(resolved) if resolved else None,
        "expectancy_r": sum(values) / len(values) if values else None,
        "avg_win_r": (sum(v for v in values if v > 0) / sum(v > 0 for v in values)) if any(v > 0 for v in values) else None,
        "avg_loss_r": (sum(v for v in values if v < 0) / sum(v < 0 for v in values)) if any(v < 0 for v in values) else None,
        "profit_factor_r": (sum(v for v in values if v > 0) / abs(sum(v for v in values if v < 0))) if any(v < 0 for v in values) else None,
    }


def confidence_calibration(rows: Sequence[Mapping[str, Any]], *, bin_size: int = 5) -> list[dict[str, Any]]:
    bins: dict[tuple[int, int], list[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        conf = _float(row.get("confidence"))
        if conf is None:
            conf = _float(row.get("guven"))
        if conf is None or _norm_outcome(row) not in {"TP", "SL"}:
            continue
        low = int(conf // bin_size) * bin_size
        bins[(low, min(100, low + bin_size - 1))].append(row)
    output = []
    for (low, high), group in sorted(bins.items()):
        stats = expectancy(group)
        empirical = stats["winrate"]
        mean_conf = sum(float(_float(r.get("confidence")) or _float(r.get("guven")) or 0) for r in group) / len(group) / 100
        output.append({"confidence_band": f"{low}-{high}", "mean_confidence": mean_conf,
                       "calibration_error": (empirical - mean_conf) if empirical is not None else None, **stats})
    return output


def grouped_expectancy(rows: Sequence[Mapping[str, Any]], keys=("asset_class", "regime")) -> list[dict[str, Any]]:
    groups: dict[tuple[str, ...], list[Mapping[str, Any]]] = defaultdict(list)
    aliases = {"asset_class": ("asset_class", "varlik_sinifi"), "regime": ("regime", "rejim"),
               "quality": ("quality", "kalite"), "symbol": ("symbol", "sembol")}
    for row in rows:
        values = []
        for k in keys:
            value = next((str(row.get(a)) for a in aliases.get(k, (k,)) if row.get(a)), None)
            if not value and k == "asset_class":
                value = infer_asset_class(str(row.get("symbol") or row.get("sembol") or ""))
            values.append(value or "UNKNOWN")
        group_key = tuple(values)
        groups[group_key].append(row)
    result = []
    for key, group in sorted(groups.items()):
        result.append({k: v for k, v in zip(keys, key)} | expectancy(group))
    return result


def threshold_sweep(rows: Sequence[Mapping[str, Any]], *, field: str = "confidence", thresholds: Iterable[int] = range(50, 86, 2), min_trades: int = 10) -> list[dict[str, Any]]:
    alias = "guven" if field == "confidence" else field
    output = []
    for threshold in thresholds:
        subset = [r for r in rows if (_float(r.get(field)) if _float(r.get(field)) is not None else _float(r.get(alias))) is not None and
                  float(_float(r.get(field)) if _float(r.get(field)) is not None else _float(r.get(alias))) >= threshold]
        stats = expectancy(subset)
        stats.update({"field": field, "threshold": threshold, "eligible_rows": len(subset), "enough_sample": stats["trades"] >= min_trades})
        output.append(stats)
    return output



def threshold_grid(rows: Sequence[Mapping[str, Any]], *, score_thresholds=range(50, 81, 5), confidence_thresholds=range(50, 81, 5), min_trades: int = 10) -> list[dict[str, Any]]:
    """Two-dimensional frequency/expectancy trade-off surface."""
    output = []
    for score_min in score_thresholds:
        for conf_min in confidence_thresholds:
            subset = []
            for r in rows:
                score = _float(r.get("score"))
                conf = _float(r.get("confidence"))
                if conf is None:
                    conf = _float(r.get("guven"))
                if score is None or conf is None:
                    continue
                if score >= score_min and conf >= conf_min:
                    subset.append(r)
            stats = expectancy(subset)
            output.append({"score_threshold": score_min, "confidence_threshold": conf_min,
                           "eligible_rows": len(subset), "eligibility_rate": len(subset) / len(rows) if rows else 0.0,
                           "enough_sample": stats["trades"] >= min_trades, **stats})
    return output


def best_thresholds(rows: Sequence[Mapping[str, Any]], *, min_trades: int = 30) -> dict[str, Any] | None:
    candidates = [r for r in threshold_grid(rows, min_trades=min_trades)
                  if r["enough_sample"] and r.get("expectancy_r") is not None]
    if not candidates:
        return None
    return max(candidates, key=lambda r: (r["expectancy_r"], r["trades"]))

def feature_attribution(rows: Sequence[Mapping[str, Any]], *, feature_field: str = "features", min_samples: int = 20) -> list[dict[str, Any]]:
    """Measure conditional expectancy lift; this does NOT auto-write live weights."""
    feature_rows: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    baseline = expectancy(rows)
    baseline_exp = baseline["expectancy_r"]
    for row in rows:
        raw = row.get(feature_field) or row.get("metadata") or ""
        features: list[str] = []
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    features = [str(k).upper() for k, v in parsed.items() if v is True or (isinstance(v, (int, float)) and v > 0)]
                elif isinstance(parsed, list):
                    features = [str(x).upper() for x in parsed]
            except Exception:
                features = [x.strip().upper() for x in raw.replace(";", ",").split(",") if x.strip()]
        elif isinstance(raw, Mapping):
            features = [str(k).upper() for k, v in raw.items() if v is True]
        for feature in set(features):
            feature_rows[feature].append(row)
    output = []
    for feature, group in feature_rows.items():
        stats = expectancy(group)
        if stats["trades"] < min_samples:
            continue
        lift = None if baseline_exp is None or stats["expectancy_r"] is None else stats["expectancy_r"] - baseline_exp
        output.append({"feature": feature, "expectancy_lift_r": lift, **stats})
    return sorted(output, key=lambda x: (x["expectancy_lift_r"] is not None, x["expectancy_lift_r"] or -999), reverse=True)


def full_research_report(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "overall": expectancy(rows),
        "confidence_calibration": confidence_calibration(rows),
        "asset_regime": grouped_expectancy(rows, ("asset_class", "regime")),
        "quality": grouped_expectancy(rows, ("quality",)),
        "symbol": grouped_expectancy(rows, ("symbol",)),
        "confidence_threshold_sweep": threshold_sweep(rows),
        "score_threshold_sweep": threshold_sweep(rows, field="score"),
        "threshold_grid": threshold_grid(rows),
        "best_thresholds_by_expectancy": best_thresholds(rows),
        "feature_attribution": feature_attribution(rows),
    }


def write_report(report: Mapping[str, Any], path: str | Path) -> Path:
    dest = Path(path); dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return dest
