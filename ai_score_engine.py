"""Regime score table.

Defaults remain deterministic and version-controlled.  Research-generated
weights are only loaded when AI_SCORE_WEIGHTS_FILE is explicitly configured,
preventing accidental self-modification from a small sample.
"""
from __future__ import annotations
import json
import os
from pathlib import Path

AI_SCORES = {
    "TREND": {"RSI": 8, "EMA": 16, "MACD": 14, "ATR": 8, "MOMENTUM": 14, "LIQUIDITY": 18,
              "DISPLACEMENT": 18, "FALSE_BREAKOUT": 10, "VOLATILITY": 10, "SQUEEZE": 8,
              "PD_ZONE": 12, "TREND_1H": 8, "TREND_4H": 16, "TREND_STRENGTH": 12},
    "RANGE": {"RSI": 18, "EMA": 8, "MACD": 8, "ATR": 6, "MOMENTUM": 8, "LIQUIDITY": 18,
              "DISPLACEMENT": 10, "FALSE_BREAKOUT": 14, "VOLATILITY": 7, "SQUEEZE": 10,
              "PD_ZONE": 18, "TREND_1H": 6, "TREND_4H": 8, "TREND_STRENGTH": 4},
}


def _load_explicit_weights() -> dict | None:
    configured = os.getenv("AI_SCORE_WEIGHTS_FILE", "").strip()
    if not configured:
        return None
    path = Path(configured)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(payload, dict) and isinstance(payload.get("proposed_weights"), dict):
        payload = payload["proposed_weights"]
    return payload if isinstance(payload, dict) else None


def active_scores() -> dict:
    return _load_explicit_weights() or AI_SCORES


def ai_score(feature, regime):
    scores = active_scores()
    regime = str(regime).upper()
    if regime not in scores:
        regime = "TREND"
    return int(scores.get(regime, {}).get(feature, 0))
