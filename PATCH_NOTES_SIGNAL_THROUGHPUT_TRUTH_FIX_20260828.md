# Signal Throughput Truth Fix — 2026-08-28

- Human-readable news/macro text no longer controls the decision state through
  the Turkish word `beklemek`. Structured news direction and strength remain
  authoritative; narrative timing caution is preserved for mandatory AI review.
- The controlled weak-M5 target bypass now accepts strict, strongly confirmed
  momentum setups from dominant MTF weight 60 (configurable) while retaining a
  maximum opposing weight of 5.
- Normal/weak confirmation, fading ADX, non-momentum regimes, price-action
  contradiction, third-M5 congestion, and M15/H1/H4 confluence still block.
- Minimum RR, structural stop, execution-distance, live IG, AI, and Telegram
  delivery gates are unchanged.
- Added regressions for the production NAS100 narrative and 75/0 MTF case.
- Full test suite: 657 passed.

New optional environment settings:

```env
TARGET_M5_BYPASS_MIN_DOMINANT_WEIGHT=60
TARGET_M5_BYPASS_MAX_OPPOSING_WEIGHT=5
```
