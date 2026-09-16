# FIX 2026-09-11 — Scalp Neutral TF Alignment Bridge

## Runtime diagnosis
Post-deploy logs showed the live-quote failure was no longer the active bottleneck. The dominant current blockers were TREND_ALIGNMENT / NO_DIRECTION, while several otherwise viable scalp candidates carried M5_NEUTRAL or M15_NEUTRAL soft evidence.

## Change
`market_analyst/decision.py` now includes `SCALP_NEUTRAL_TF_BRIDGE_ENABLED` (default `true`).

A neutral lower timeframe is treated as absence of directional evidence rather than an opposite signal in two tightly bounded scalp cases:

1. M15 is with the candidate, M5 is neutral, H1/H4 are aligned or neutral, and at least one of H1/H4 confirms the candidate.
2. M5 is with the candidate, M15 is neutral, H1 confirms the candidate and H4 is aligned or neutral.

The bridge returns `PULLBACK_CONTINUATION`, so all downstream structure, price-action, correlation, stop, real target, RR >= 1.15, confirmation, AI review, and final execution gates still apply.

## Hard safety preserved
- Opposite M5 is never bridged.
- Opposite M15 is never bridged.
- Manipulation/unknown regime blocks unchanged.
- Real PA/correlation contradictions unchanged.
- RR minimum unchanged at 1.15.
- Final live execution gate unchanged.
- Capital protection / loss streak / session / freshness protections unchanged.

## Optional ENV
- `SCALP_NEUTRAL_TF_BRIDGE_ENABLED=true`
- `SCALP_NEUTRAL_TF_BRIDGE_MAX_OPPOSING_WEIGHT=25`
- `SCALP_NEUTRAL_TF_BRIDGE_MIN_DOMINANT_WEIGHT=20`

## Tests
- New regression suite: `tests/test_scalp_neutral_tf_bridge_20260911.py`
- Focused related tests: 80 passed.
- Main suite excluding the known heavy 52-asset budget simulation: 819 passed.
- `test_52_asset_budget_runtime.py` exceeded the local execution timeout; no assertion failure was observed.
