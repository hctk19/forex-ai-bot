# IG Stream Index Freshness Fix — 2026-08-27

- GER40, UK100, US30, NAS100 and SPX500 now read fresh, completed M5 candles
  already persisted by the active IG stream before attempting IG historical REST.
- M15 can be reconstructed from the same canonical persisted M5 family when
  enough completed history exists.
- An exhausted IG historical allowance no longer forces these indices directly
  onto stale Yahoo intraday candles.
- Insufficient or stale persisted history is never accepted; the existing
  IG REST and Yahoo fallback chain remains intact.
- EU50 is unchanged because it is not part of the configured IG stream universe.
- Minimum RR, TP1 truth, stop safety and AI hard gates are unchanged.
- Verification: 656/656 tests passed before packaging.
