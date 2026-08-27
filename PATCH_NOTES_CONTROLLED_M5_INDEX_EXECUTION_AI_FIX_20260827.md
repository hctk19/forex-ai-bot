# Controlled M5 Cluster and Index Execution AI Fix

Production evidence from scans 11-12 showed two distinct near misses:

- GER40 passed the real target and minimum RR gates with RR 1.80, but a
  global 1.00 ATR target-distance rule blocked its 0.93 ATR M15 target.
- EUR/AUD had two weak M5 micro zones ending at 0.413 ATR before a valid H1
  target, narrowly above the old 0.35 ATR cluster cap.

Changes:

- The two-zone M5 micro-cluster cap is 0.45 ATR. It still cannot bypass a third
  M5 barrier, an M15/H1 confluence barrier, strength above 65, or an HTF target
  that fails the unchanged minimum RR.
- Index TP1 distance uses a 0.90 ATR floor; other asset classes retain 1.00 ATR.
- The index exception is allowed only after a real M5 micro-zone bypass, with
  A/A+ quality, strong/breakout/expansion regime, alignment >= 90, dominant
  weight >= 85, opposing weight <= 5, unchanged RR, and an M15-or-higher target.
- Controlled index structural stop distance remains at least 0.50 ATR. Plans
  below that floor remain blocked.
- Every M5 micro-zone bypass adds mandatory AI review flags. Final IG price,
  spread, entry-band and RR checks remain fail-closed.

No new Render environment variable is required. Optional kill/tuning controls
remain available through the existing `TARGET_M5_BYPASS_*` variables and
`STRICT_CONTROLLED_INDEX_MIN_STOP_ATR`.

Validation: 653/653 tests passed on 2026-08-27.
