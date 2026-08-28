# Index Intraday History Stitch Fix — 2026-08-28

## Production evidence

The delayed IG M5 reconciliation was accepted in production, but NAS100 and
GER40 were still blocked by a stale Yahoo intraday tail (`19:45` from the prior
cash session).  Persistent IG M5 already supplied the current market, while
M15/H1 required a longer EMA200 warm-up history than the stream had accumulated.

## Fix

- Aggregate complete, contiguous persistent IG M5 candles into current M15 and
  H1 segments using the existing canonical aggregator.
- Use overlapping cash-session observations to validate and normalize the
  Yahoo/IG price-family ratio.
- Retain normalized Yahoo candles only before the first IG-derived candle as
  historical EMA200 backfill; IG owns the current overlapping segment.
- Require at least five overlap observations, a scale ratio between 0.80 and
  1.20, a current complete IG bucket and at least 200 stitched rows.
- Preserve hard blocking when any validation fails.

No minimum RR, stop, AI, spread, live-price or Telegram rule was relaxed.

## Verification

- Focused index/data-safety regressions: 33 passed.
- Full suite: 673 passed.
