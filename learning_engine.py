"""Evidence-based research recommendations for score weights.

This module intentionally DOES NOT mutate live weights automatically.  It uses
conditional expectancy lift and minimum-sample guards, producing a proposal that
must be reviewed/approved before deployment.
"""
from __future__ import annotations
import json
from pathlib import Path
from typing import Any, Mapping, Sequence
from ai_score_engine import AI_SCORES
from research_engine import feature_attribution, load_rows


def recommend_weights(rows: Sequence[Mapping[str, Any]], *, min_samples: int = 30, max_step: int = 2) -> dict[str, Any]:
    proposal: dict[str, dict[str, int]] = {regime: dict(weights) for regime, weights in AI_SCORES.items()}
    evidence: list[dict[str, Any]] = []
    all_attribution: dict[str, list[dict[str, Any]]] = {}
    for regime, weights in proposal.items():
        regime_rows = [r for r in rows if str(r.get("regime") or r.get("rejim") or "").upper().startswith(regime)]
        if not regime_rows:
            regime_rows = list(rows)
        attribution = feature_attribution(regime_rows, min_samples=min_samples)
        all_attribution[regime] = attribution
        by_feature = {r["feature"].upper(): r for r in attribution}
        for feature, old in list(weights.items()):
            stat = by_feature.get(feature.upper())
            if not stat or stat.get("expectancy_lift_r") is None:
                continue
            lift = float(stat["expectancy_lift_r"])
            step = 0
            if lift >= 0.20: step = max_step
            elif lift >= 0.08: step = 1
            elif lift <= -0.20: step = -max_step
            elif lift <= -0.08: step = -1
            new = max(0, min(30, int(old) + step))
            if new != old:
                weights[feature] = new
                evidence.append({"regime": regime, "feature": feature, "old": old, "proposed": new,
                                 "trades": stat["trades"], "expectancy_lift_r": lift})
    return {"mode": "RECOMMENDATION_ONLY", "auto_apply": False, "proposed_weights": proposal,
            "changes": evidence, "feature_attribution_by_regime": all_attribution}


def train_weights(performance_file: str = "performance.csv", output_file: str = "ai_weights_proposal.json") -> dict[str, Any]:
    path = Path(performance_file)
    if not path.is_file():
        result = {"mode": "RECOMMENDATION_ONLY", "auto_apply": False, "reason": "NO_PERFORMANCE_FILE",
                  "proposed_weights": AI_SCORES, "changes": []}
    else:
        result = recommend_weights(load_rows(path))
    Path(output_file).write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return result


if __name__ == "__main__":
    print(json.dumps(train_weights(), indent=2, ensure_ascii=False))
