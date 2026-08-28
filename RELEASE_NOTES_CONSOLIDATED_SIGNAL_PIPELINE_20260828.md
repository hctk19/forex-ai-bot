# Consolidated Signal Pipeline Release — 2026-08-28

This release replaces the incremental 2026-08-27/28 deploy candidates.

## Production failures fixed

- Current persisted IG M5 index candles are selected before IG REST/Yahoo fallback.
- A one-completed-M5 publication delay is accepted only when the IG PRICE stream is connected, dealing is open, new entries are allowed, the gap is exactly one boundary, and candle close age is at most 15 minutes.
- Current IG M5 candles are safely aggregated into M15/H1 and stitched onto scale-validated Yahoo history while the persistent store warms up.
- Central freshness checks now evaluate the exact stitched series selected for analysis instead of reverting to stale Yahoo metadata.
- The first scan after an M15/H1 boundary accepts the immediately preceding IG-derived target candle only when the audited IG stream is exactly one M5 bar late. Two missing M5 bars, a disconnected stream, or more than one missing target bucket remain blocked.
- Index freshness is calculated from the exact series handed to the analyzer. A missing or differently keyed Yahoo cache record can no longer override a current selected snapshot, while a truly stale selected series remains blocked even if provider metadata claims freshness.
- Pre-broker AI review no longer treats absent bid/ask/spread as an automatic rejection. Live bid/ask, spread, entry band, price age and final RR remain mandatory in the deterministic broker gate after AI.
- Trade AI context is compacted and bounded; repeated scans of the same semantic setup reuse cache despite a changed scan timestamp or immaterial float jitter.

## Safety retained

- Minimum RR is unchanged.
- A/A+ qualification is unchanged.
- Stale/insufficient/unvalidated data remains blocked.
- Material plan changes invalidate AI cache.
- Live IG execution, spread, entry-distance and final RR checks cannot be bypassed.
- Only one selected trade candidate per scan can reach trade AI under the recommended production limits.

## Verification

- Production-log replay covers the NAS100 stale-Yahoo/current-IG conflict.
- Focused combined regression: 106 passed.
- Full source regression: 680 passed.
