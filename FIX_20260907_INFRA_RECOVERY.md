# 2026-09-07 Infrastructure Recovery Fix

This patch does not relax trading filters, RR, stop, target, trend, structure, safety, or AI approval rules.

## Fixes
- `CAPITAL_PROTECTION_MODE` now defaults consistently to `false` in the forced-quota path. Explicit `true` still disables quota promotion.
- Commodity intraday recovery can stitch stale Yahoo history (backfill only) to a fresh completed IG M5 live tail for XAU/XAG/WTI/BRENT/NATGAS.
- The hybrid path never treats stale Yahoo data as current and never fabricates candles. It requires a current IG M5 tail, bounded price-family normalization (0.80-1.20), full requested history, and the normal final commodity validation.
- M15/H1/H4 live tails are derived only from completed IG M5 candles.

## Render environment required
Set:
- OPENAI_MAX_CALLS_PER_DAY=30
- OPENAI_MAX_INPUT_TOKENS_PER_DAY=600000
- OPENAI_MAX_OUTPUT_TOKENS_PER_DAY=60000
- OPENAI_WEB_FINAL_INPUT_OVERFLOW=90000
- OPENAI_TRADE_FINAL_INPUT_OVERFLOW=120000
- OPENAI_TRADE_FINAL_INPUT_GUARANTEE=25000
- OPENAI_WEB_ESTIMATED_INPUT_RESERVE=45000
- OPENAI_TRADE_ESTIMATED_INPUT_RESERVE=15000
- CAPITAL_PROTECTION_MODE=false

The 600k input ceiling is sized for the observed 23 calls / 411,427 input tokens while the 30-call hard cap remains unchanged.
