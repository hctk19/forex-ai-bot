# 2026-09-07 Market Family Live Recovery Final

## Fixed from production logs

1. Commodity IG/Yahoo price-family stitching
   - XAU stays 1:1.
   - XAG / WTI / BRENT use only allow-listed IG 0.01 normalization when validated against Yahoo analytical history.
   - NATGAS uses only allow-listed IG 0.001 normalization when validated.
   - Arbitrary scales remain fail-closed.

2. Commodity H4 context handling
   - Direct completed M5 -> H4 aggregation is supported.
   - H4 is context-only for commodity scalp analysis. If and only if M5/M15/H1/D1/W1 are present, H4 alone may be unavailable without discarding the whole snapshot.
   - No H4 candle is fabricated.

3. Global index intraday recovery
   - Direct completed M5 -> H4 aggregation is supported.
   - Yahoo historical backfill can be stitched to current IG M5-derived index candles when weekend/session boundaries leave no overlapping timestamps.
   - Boundary normalization remains bounded to 0.80-1.20 and fails closed outside that range.
   - H1/H4 no longer require four derived target candles; one current completed broker-derived context candle is sufficient because EMA history remains Yahoo backfill.

4. OpenAI budget protection
   - Web research cannot consume the final Trade AI output budget.
   - Default per-call output caps: web 3000, Trade AI 2000.
   - Existing daily call/input/output ceilings remain in force; this patch does not raise them.

## Optional environment overrides

COMMODITY_H4_CONTEXT_OPTIONAL=true
OPENAI_TRADE_FINAL_OUTPUT_GUARANTEE=6000
OPENAI_WEB_MAX_OUTPUT_TOKENS_PER_CALL=3000
OPENAI_TRADE_MAX_OUTPUT_TOKENS_PER_CALL=2000

Existing recommended daily limits remain unchanged:
OPENAI_MAX_CALLS_PER_DAY=30
OPENAI_MAX_INPUT_TOKENS_PER_DAY=600000
OPENAI_MAX_OUTPUT_TOKENS_PER_DAY=60000

## Verification

- 782 fast/regression tests passed.
- 2/2 heavy 52-asset budget/runtime tests passed.
