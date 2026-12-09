# Phase 3 — simpler family entries in shadow mode

Enable with `PAPER_PHASE3_SHADOW_ENABLED=true` on the existing instrument PAPER worker. The main strategy, #79 lane, agents, production positions and Telegram delivery continue independently. The new journal is `phase3_simple_v1.sqlite3`.

| Family | Context | Single trigger | Difference from #79 |
| --- | --- | --- | --- |
| Forex | H1 direction and M15 EMA frozen before trigger | A closed M5 retests the level and closes on its directional side | Drops mandatory M15 trend alignment, previous-bar reclaim and break of its extreme |
| Metals | Prior 12 completed M15 candles form a frozen band | A single closed M5 sweeps exactly one edge and closes inside | Drops the two-close sequence and H1 efficiency/direction veto |
| Energy | A prior M5 close broke the preceding 12-bar range | A closed M5 first retests the broken level and closes beyond it | Drops mandatory H1/M15 alignment, body shape and uninterrupted hold |
| Indices | A post-window breakout of the same exchange-local 30-minute opening band | A closed M5 first retests the opening band and closes outside | Drops mandatory H1/M15 alignment and sustained close/hold requirements |

The opportunity key is version, instrument and UTC M5 opening time. The main baseline data is the actual decision for that input. The separately logged #79 status is its planner result. An experiment position is extra when a known main decision did not open for that candle. If the main later opens on the same candle, the classification changes. Phase 3 positions are independent simulated observations, so simultaneous opportunities are retained and their returns must not be interpreted as portfolio returns.

Technical vetoes cover unverified/stale/missing data, broker closure, invalid structural stop, inadequate reward/risk at the first eligible cached post-close quote and excessive risk. The stop is beyond the retest/sweep extreme and level with the existing instrument buffer. The nearest opposing confirmed structure is fixed before rechecking at bid/ask. An insufficient ratio at this quote ends this candidate. The M5 body ratio, H1 efficiency, M15 alignment and H1 directional agreement are recorded with values and thresholds. H1 direction selects context only for FX. The comparison is one bundled entry hypothesis; associations with individual quality scores are observational.

The simulation uses the current paper observer with one structural target, no new protective exits and the existing spread/price-friction convention. Outcomes start with the first fully observable M5 after the simulated fill. A missing path or price-source switch is ambiguous, as is a bar that touches stop and target without an established order. USD risk at minimum lot is checked when normalized instrument contract metadata is configured. Otherwise the logged risk limit is a virtual paper budget.

`PAPER_PHASE3_PAIR` logs the candidate, actual baseline decision, simplified decision and #79 planner checks. `PAPER_PHASE3_SCAN` reports retained pairs, additional shadow trades, exact outcomes, ambiguous outcomes and mean R by family. Rows without simulated positions are retained for seven days. The feature has no auto-promotion. Sample size and later paper validation govern any future decision.
