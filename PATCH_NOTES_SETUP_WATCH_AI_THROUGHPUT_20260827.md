# Setup Watch + Controlled AI Throughput Fix

- A/A+ candidates touching only the shallow edge of an opposing zone are no
  longer discarded before AI. They require strong confirmation, a valid plan,
  unchanged minimum RR, and mandatory AI timing review.
- Deep opposing-zone entries remain deterministic hard blocks.
- A/A+ candidates blocked only by `OPPOSING_ZONE_ENTRY` are persisted for 90
  minutes by default.
- Watched setups require two distinct completed M5 closes beyond the zone, or
  a later completed-candle breakout/retest, before becoming confirmed.
- A confirmed watch never creates a trade by itself. The current scan must
  still produce an A/A+ BUY/SELL plan with valid stop, targets, RR, freshness,
  and all other safety checks; final AI and IG execution checks still apply.
- No automatic broker execution was added.

Optional kill switches / limits:

```env
AI_OPPOSING_ZONE_EDGE_REVIEW_ENABLED=true
AI_OPPOSING_ZONE_EDGE_MAX_DEPTH_RATIO=0.15
AI_OPPOSING_ZONE_EDGE_MAX_DEPTH_ATR=0.15
SETUP_WATCH_RECHECK_ENABLED=true
SETUP_WATCH_TTL_MINUTES=90
```
