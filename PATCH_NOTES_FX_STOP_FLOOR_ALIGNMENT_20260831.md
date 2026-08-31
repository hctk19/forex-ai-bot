# FX Stop Floor Alignment — 2026-08-31

## Production symptom

An EUR/SEK BUY candidate reached A+ quality with strict 100/100 trend
alignment, strong confirmation and RR 1.6473, but the final safety gate
downgraded it to `SETUP_WATCH / STOP_TOO_TIGHT` because its structural stop
was 0.998433 ATR.

## Root cause

FX trade-plan normalization and execution-distance validation used a 0.80 ATR
floor while final strict safety used 1.00 ATR. A candidate could therefore pass
the complete deterministic funnel and still be guaranteed to fail at the final
safety check.

## Fix

- All FX planning, execution-distance and final-safety checks now share the
  effective `STRICT_MIN_STOP_ATR_FOREX` floor, never below 1.00 ATR.
- FX stops below that floor are widened beyond the existing structural
  invalidation zone; targets are not moved and RR is recomputed.
- A tiny numerical comparison tolerance only prevents an exactly normalized
  1.00 ATR float from being reported as 0.9999999999. It does not admit a
  genuinely sub-threshold stop.
- The exact EUR/SEK production values are covered by a regression test.

## Verification

- Source tree: `688 passed`
- Expected EUR/SEK result after normalization: stop 1.00 ATR, RR approximately
  1.6448, still above the configured 1.50 minimum.
