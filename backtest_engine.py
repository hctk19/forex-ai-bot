"""Walk-forward backtest and trade-outcome simulation for Forex AI Analyst V2.

The engine is intentionally broker/API agnostic.  A strategy evaluator receives
ONLY the history available at a replay timestamp and may reuse the same pure
rule/gate functions used by the live engine.  This avoids look-ahead leakage.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable, Mapping, Sequence, Any
import argparse
import csv
import json
import math


class Outcome(str, Enum):
    TP = "TP"
    SL = "SL"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_TRIGGERED = "NOT_TRIGGERED"
    EXPIRED = "EXPIRED"
    OPEN = "OPEN"


@dataclass(frozen=True)
class ReplaySignal:
    symbol: str
    direction: str
    created_index: int
    entry_low: float
    entry_high: float
    stop: float
    target: float
    confidence: float = 0.0
    quality: str = "B"
    regime: str = "UNKNOWN"
    asset_class: str = "UNKNOWN"
    score: float | None = None
    metadata: Mapping[str, Any] | None = None

    @property
    def entry_mid(self) -> float:
        return (self.entry_low + self.entry_high) / 2.0

    @property
    def initial_risk(self) -> float:
        return abs(self.entry_mid - self.stop)

    @property
    def planned_rr(self) -> float:
        risk = self.initial_risk
        return abs(self.target - self.entry_mid) / risk if risk > 0 else 0.0


@dataclass(frozen=True)
class BacktestResult:
    symbol: str
    direction: str
    created_index: int
    triggered_index: int | None
    resolved_index: int | None
    outcome: Outcome
    r_multiple: float | None
    entry_price: float | None
    stop: float
    target: float
    confidence: float
    quality: str
    regime: str
    asset_class: str
    score: float | None
    planned_rr: float
    metadata: Mapping[str, Any] | None = None


def _num(value: Any, default: float | None = None) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _normalize_candle(candle: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(candle)
    for key in ("open", "high", "low", "close"):
        value = _num(result.get(key))
        if value is None:
            raise ValueError(f"Candle missing finite {key}: {candle!r}")
        result[key] = value
    if result["high"] < result["low"]:
        raise ValueError("Candle high cannot be below low")
    return result


def entry_touched(signal: ReplaySignal, candle: Mapping[str, Any]) -> bool:
    c = _normalize_candle(candle)
    return c["low"] <= signal.entry_high and c["high"] >= signal.entry_low


def _entry_fill(signal: ReplaySignal, candle: Mapping[str, Any]) -> float:
    """Conservative band fill: use band edge first crossed from candle open.

    This is deterministic and avoids granting the backtest a magically optimal
    fill inside the entry band.
    """
    c = _normalize_candle(candle)
    if signal.entry_low <= c["open"] <= signal.entry_high:
        return float(c["open"])
    if c["open"] < signal.entry_low:
        return signal.entry_low
    if c["open"] > signal.entry_high:
        return signal.entry_high
    return signal.entry_mid


def _bar_hits(level: float, candle: Mapping[str, Any]) -> bool:
    c = _normalize_candle(candle)
    return c["low"] <= level <= c["high"]


def simulate_signal(
    signal: ReplaySignal,
    candles: Sequence[Mapping[str, Any]],
    *,
    entry_valid_bars: int = 12,
    max_holding_bars: int = 48,
    ambiguous_policy: str = "AMBIGUOUS",
) -> BacktestResult:
    """Replay entry -> SL/TP chronology without inventing intrabar ordering.

    If SL and TP are both inside the same OHLC bar, the result is AMBIGUOUS by
    default.  `ambiguous_policy=SL` can be used for deliberately conservative
    stress testing, but never silently assumes TP first.
    """
    if signal.direction.upper() not in {"BUY", "SELL"}:
        raise ValueError("direction must be BUY or SELL")
    if signal.entry_low > signal.entry_high:
        raise ValueError("entry_low cannot exceed entry_high")
    if signal.initial_risk <= 0:
        raise ValueError("stop must differ from entry")

    start = max(0, int(signal.created_index) + 1)
    trigger_end = min(len(candles), start + max(1, int(entry_valid_bars)))
    triggered_index = None
    entry_price = None
    for idx in range(start, trigger_end):
        if entry_touched(signal, candles[idx]):
            triggered_index = idx
            entry_price = _entry_fill(signal, candles[idx])
            break

    if triggered_index is None:
        return BacktestResult(
            signal.symbol, signal.direction.upper(), signal.created_index,
            None, None, Outcome.NOT_TRIGGERED, None, None, signal.stop,
            signal.target, signal.confidence, signal.quality, signal.regime,
            signal.asset_class, signal.score, signal.planned_rr, signal.metadata,
        )

    end = min(len(candles), triggered_index + max(1, int(max_holding_bars)))
    for idx in range(triggered_index, end):
        bar = candles[idx]
        hit_sl = _bar_hits(signal.stop, bar)
        hit_tp = _bar_hits(signal.target, bar)
        if hit_sl and hit_tp:
            outcome = Outcome.SL if ambiguous_policy.upper() == "SL" else Outcome.AMBIGUOUS
            r = -1.0 if outcome == Outcome.SL else None
            return BacktestResult(signal.symbol, signal.direction.upper(), signal.created_index,
                                  triggered_index, idx, outcome, r, entry_price, signal.stop,
                                  signal.target, signal.confidence, signal.quality, signal.regime,
                                  signal.asset_class, signal.score, signal.planned_rr, signal.metadata)
        if hit_sl:
            return BacktestResult(signal.symbol, signal.direction.upper(), signal.created_index,
                                  triggered_index, idx, Outcome.SL, -1.0, entry_price, signal.stop,
                                  signal.target, signal.confidence, signal.quality, signal.regime,
                                  signal.asset_class, signal.score, signal.planned_rr, signal.metadata)
        if hit_tp:
            risk = abs(float(entry_price) - signal.stop)
            realized = abs(signal.target - float(entry_price)) / risk if risk else signal.planned_rr
            return BacktestResult(signal.symbol, signal.direction.upper(), signal.created_index,
                                  triggered_index, idx, Outcome.TP, realized, entry_price, signal.stop,
                                  signal.target, signal.confidence, signal.quality, signal.regime,
                                  signal.asset_class, signal.score, signal.planned_rr, signal.metadata)

    return BacktestResult(signal.symbol, signal.direction.upper(), signal.created_index,
                          triggered_index, None, Outcome.EXPIRED, 0.0, entry_price, signal.stop,
                          signal.target, signal.confidence, signal.quality, signal.regime,
                          signal.asset_class, signal.score, signal.planned_rr, signal.metadata)


Evaluator = Callable[[int, Mapping[str, Sequence[Mapping[str, Any]]]], Iterable[ReplaySignal]]


def walk_forward_backtest(
    histories: Mapping[str, Sequence[Mapping[str, Any]]],
    evaluator: Evaluator,
    *,
    primary_timeframe: str = "5m",
    warmup_bars: int = 250,
    entry_valid_bars: int = 12,
    max_holding_bars: int = 48,
    ambiguous_policy: str = "AMBIGUOUS",
) -> list[BacktestResult]:
    """Run a no-lookahead replay.

    At replay index `i`, every timeframe passed to evaluator is sliced to data
    ending at i (or the corresponding shorter available history).  Evaluators
    should return zero or more ReplaySignal objects with created_index=i.
    """
    if primary_timeframe not in histories:
        raise ValueError(f"Missing primary timeframe {primary_timeframe}")
    total = len(histories[primary_timeframe])
    results: list[BacktestResult] = []
    for i in range(max(1, warmup_bars), total - 1):
        visible: dict[str, Sequence[Mapping[str, Any]]] = {}
        for tf, series in histories.items():
            # Same-index slicing is exact for aligned test fixtures. Production
            # adapters should pre-align TF series by timestamp before calling.
            visible[tf] = series[: min(len(series), i + 1)]
        for signal in evaluator(i, visible) or ():
            if signal.created_index != i:
                signal = ReplaySignal(**{**asdict(signal), "created_index": i})
            results.append(simulate_signal(signal, histories[primary_timeframe],
                                           entry_valid_bars=entry_valid_bars,
                                           max_holding_bars=max_holding_bars,
                                           ambiguous_policy=ambiguous_policy))
    return results


def summarize_results(results: Sequence[BacktestResult]) -> dict[str, Any]:
    triggered = [r for r in results if r.outcome not in {Outcome.NOT_TRIGGERED}]
    resolved = [r for r in triggered if r.outcome in {Outcome.TP, Outcome.SL}]
    wins = sum(r.outcome == Outcome.TP for r in resolved)
    losses = sum(r.outcome == Outcome.SL for r in resolved)
    r_values = [float(r.r_multiple) for r in resolved if r.r_multiple is not None]
    return {
        "signals": len(results),
        "triggered": len(triggered),
        "not_triggered": sum(r.outcome == Outcome.NOT_TRIGGERED for r in results),
        "tp": wins,
        "sl": losses,
        "ambiguous": sum(r.outcome == Outcome.AMBIGUOUS for r in triggered),
        "expired": sum(r.outcome == Outcome.EXPIRED for r in triggered),
        "resolved": len(resolved),
        "winrate": (wins / len(resolved)) if resolved else None,
        "expectancy_r": (sum(r_values) / len(r_values)) if r_values else None,
        "profit_factor_r": (
            sum(v for v in r_values if v > 0) / abs(sum(v for v in r_values if v < 0))
            if any(v < 0 for v in r_values) else None
        ),
    }


def write_results_csv(results: Sequence[BacktestResult], path: str | Path) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    rows = [asdict(r) | {"outcome": r.outcome.value, "metadata": json.dumps(r.metadata or {}, ensure_ascii=False)} for r in results]
    fields = list(rows[0].keys()) if rows else list(asdict(BacktestResult(
        "", "BUY", 0, None, None, Outcome.OPEN, None, None, 1, 2, 0, "B", "UNKNOWN", "UNKNOWN", None, 1, None
    )).keys())
    with destination.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return destination


def _cli() -> None:
    parser = argparse.ArgumentParser(description="Outcome simulator for pre-generated historical signals")
    parser.add_argument("signals_csv", help="CSV containing ReplaySignal fields")
    parser.add_argument("candles_csv", help="OHLC CSV ordered oldest -> newest")
    parser.add_argument("--out", default="backtest_results.csv")
    args = parser.parse_args()
    with open(args.candles_csv, newline="", encoding="utf-8-sig") as h:
        candles = [_normalize_candle(r) for r in csv.DictReader(h)]
    with open(args.signals_csv, newline="", encoding="utf-8-sig") as h:
        signals = []
        for r in csv.DictReader(h):
            signals.append(ReplaySignal(
                symbol=r["symbol"], direction=r["direction"], created_index=int(r["created_index"]),
                entry_low=float(r["entry_low"]), entry_high=float(r["entry_high"]), stop=float(r["stop"]),
                target=float(r["target"]), confidence=float(r.get("confidence") or 0), quality=r.get("quality") or "B",
                regime=r.get("regime") or "UNKNOWN", asset_class=r.get("asset_class") or "UNKNOWN",
                score=_num(r.get("score")),
            ))
    results = [simulate_signal(s, candles) for s in signals]
    write_results_csv(results, args.out)
    print(json.dumps(summarize_results(results), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    _cli()
