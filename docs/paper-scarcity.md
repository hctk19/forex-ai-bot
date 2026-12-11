# PAPER scarcity experiments

Enable `PAPER_SCARCITY_EXPERIMENTS_ENABLED=true` on the paper worker.

- Use the existing broker-open scan ledger to promote at most one symbol per family in the normal scan order after two consecutive recorded misses. Long tied streaks retain the existing rotating priority. The same provider budgets, market checks, and complete-bar assembly still apply. No additional request budget is introduced by the ranking.
- The isolated `confirmed_chase_retest` entry lane covers breakouts and opening ranges. It requires a closed directional breakout, an earlier same-candle baseline observation with an expansion/quote-chase refusal, the first exact closed retest within six M5 bars, and a fresh realtime quote at or after retest close. Normal risk/news/sizing checks of EntryLab still apply. The lane uses local quotes, produces no Telegram opening signal, and has no promotion logic.
- Coverage is measured in `V3_SCAN_HEALTH` and `PAPER_CANDLE_CONTINUITY`; priority in `PAPER_REPAIR_PRIORITY`. Retest candidates and realized outcomes use the existing EntryLab comparison and V4 validation reports. Portfolio admission in each lane stays independent. Treat 20+20 as review windows, not proof of profitability.
