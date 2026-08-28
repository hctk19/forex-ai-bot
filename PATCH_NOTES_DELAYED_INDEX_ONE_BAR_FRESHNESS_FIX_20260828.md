# Delayed Index One-Bar Freshness Fix — 2026-08-28

## Production evidence

IG reported `DEAL`, a connected PRICE/CHART stream and no stale symbols for
GER40 and NAS100.  The delayed CHART stream consistently published the latest
completed M5 candle one boundary behind the theoretical UTC boundary.  The
central freshness gate required an exact boundary match and blocked otherwise
strong index candidates before trade-plan and RR calculation.

## Controlled reconciliation

An `ig_persistent` index M5 candle may now be treated as usable only when all
of the following are true:

- IG PRICE stream is connected and new entries are allowed.
- IG explicitly reports delayed pricing.
- The provider rejection is exactly `MISSING_EXPECTED_COMPLETED_M5`.
- The missing gap is no more than one M5 boundary (300 seconds).
- The completed candle is no more than 900 seconds old after its close.

Two missing boundaries, disconnected/closed markets, non-delayed data and old
candles remain blocked.  Final AI, RR, stop, spread and manual live-price
verification rules are unchanged.

## Verification

- Focused index/delayed-data regressions: 30 passed.
- Full suite: 670 passed.
