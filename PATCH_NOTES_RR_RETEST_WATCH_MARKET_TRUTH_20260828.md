# RR Retest Watch + Market Truth Fix

- Propagates the authoritative candle/session `market_open` value into the
  deterministic execution gate when the quote object has no session value.
- Prevents closed index sessions from passing execution with
  `market_open=None`.
- Adds a persistent RR-retest watch for every supported instrument, not only
  NAS100.
- Watches only strict-trend, strong-confirmation candidates with confidence
  >=68, opposing MTF weight <=5, and RR at least 80% of the unchanged minimum.
- Computes the entry price needed to satisfy the configured minimum RR and
  waits for a completed M5 candle to reach it.
- Never lowers asset minimum RR and never bypasses the normal quality, AI,
  live-price, spread, freshness, session, or Telegram gates.
- Adds regression coverage for market-session propagation, near-RR selection,
  weak-RR rejection, closed-market rejection, and closed-candle retest state.
