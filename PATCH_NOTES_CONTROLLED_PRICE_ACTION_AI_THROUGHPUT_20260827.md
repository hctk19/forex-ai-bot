# Controlled Price-Action AI Throughput Fix

This patch removes one false deterministic bottleneck without lowering the
minimum RR, stop, data-integrity or live-execution requirements.

- One moderate opposing `false_breakout` may continue only when confidence is
  at least 68, MTF alignment is strict and at least 90, dominant/opposing trend
  weights are at least 60 / at most 5, ADX is at least 25, and independent
  confirmation is at least 6-to-1.
- Supporting/opposing price-action scores must be at least 25 / at most 40,
  with a maximum 15-point opposing gap.
- Eligible candidates are marked for mandatory AI review; the AI cannot bypass
  stop, TP1 RR, data freshness, spread or live-price checks.
- BOS, CHOCH, displacement, multiple contradictions and severe price-action
  score conflicts remain deterministic hard blocks.
- Existing isolated rejection-wick behavior remains backward compatible.
- New `CONTROLLED_PRICE_ACTION_AI_PATH` telemetry explains every pass/block.

Default environment thresholds are embedded; no new Render variable is
required. The values can be overridden with the `CONTROLLED_PRICE_ACTION_*`
variables documented in `market_analyst/decision.py`.

Validation: 650/650 tests passed on 2026-08-27.
