# Forward check of Phase 3 M5 outcomes

Enable `PAPER_PHASE3_PATH_AUDIT_ENABLED=true` alongside the Phase 3 shadow. The default is off.
Only newly opened Phase 3 trades enroll. Control positions, baseline positions, notifications,
entry eligibility, historic results and the original validation cohorts remain unchanged.

The side table `phase3_path_v1` observes each trade from the candle containing the fill.
An entry inside an M5 candle leaves the pre-fill and post-fill extremes unordered. A touch
of either barrier anywhere on that candle is therefore ambiguous for the audit, regardless
of the control result. An untouched candle is safe to advance. From then on, complete M5
candles are checked chronologically. A missing expected candle or changed provider before
resolution is ambiguous. A gap after a known exit cannot retroactively invalidate it.

Like the control, this audit models a constant entry spread, estimated friction and worse
stop-gap fills. These are simulated prices. No tick reconstruction or realized costs are implied.
`PAPER_PHASE3_PATH` records each terminal decision. `PAPER_PHASE3_PATH_SUMMARY` compares the
same enrolled positions, including how many were resolved only on either side and mean R
difference on jointly resolved pairs. These are coverage diagnostics. Selective exclusion can
change a mean in either direction and does not establish improved trading performance.
