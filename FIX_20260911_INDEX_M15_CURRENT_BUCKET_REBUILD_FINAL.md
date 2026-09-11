# FIX 2026-09-11 — Index M15 Current-Bucket Rebuild

## Production symptom
US30 / GER40 / UK100 / SPX500 (and occasionally NAS100) had fresh IG PRICE/M5 stream data while Yahoo M15 had stopped at the cash-session tail. The router could derive exactly one current, fully completed M15 candle from persistent IG M5, but `_stitch_index_intraday_history()` rejected it because M15 required at least two IG-derived M15 buckets.

Typical runtime state:
- IG M5 persistent: 5-7 completed rows
- derived M15: 1 exact completed current bucket
- `derived_latest == expected`
- Yahoo M15 stale
- result incorrectly: `CURRENT_IG_BUCKET_UNAVAILABLE`

## Change
`market_analyst/provider_router.py`

M15 stitch now accepts one IG-derived M15 bucket **only when that bucket is the exact current expected completed M15 candle**. Older history is still supplied by normalized Yahoo backfill.

Safety is unchanged:
- incomplete M15 buckets are never used;
- one stale/prior M15 bucket cannot authorize the delayed-boundary path;
- delayed-boundary exception still requires at least two derived M15 buckets;
- price-family normalization remains constrained to 0.80-1.20;
- central freshness / execution gate remains authoritative;
- DEAL/new-entry IG stream state is still required;
- RR, stop/target, manipulation and final live-execution controls are unchanged.

## Tests
Added regression coverage for:
1. 5 completed IG M5 rows -> exactly one current M15 bucket -> successful Yahoo+IG stitch.
2. One old M15 bucket when the current expected bucket is absent -> still rejected.

Validation in this environment:
- index intraday focused suite: 26 passed
- main suite excluding the intentionally heavy 24h production-budget simulation file: 810 passed
- 48-asset cold-start/cache reuse production test: 1 passed
- 24h production-budget simulation: environment timeout (>360s), no assertion failure observed

No change to `decision.py`.
