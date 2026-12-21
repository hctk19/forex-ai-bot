# V5.1 PAPER

This version runs alongside the Phase 3 M5 audit. It cannot create orders,
send entry signals, change the baseline or promote strategies. Set
PAPER_V51_ENABLED=false to disable it. PAPER_PHASE3_PATH_AUDIT_ENABLED
must be active. Old positions are never enrolled retroactively.

## Forward comparison

The phase3 shadow SQLite database stores one v51_paper decision per enrolled
trade. Its payload freezes the observed executable entry, stop, target, spread
fraction and configured risk assessment at entry. Compare cumulative cohorts
in PAPER_V51_SCAN and PAPER_V51_DAILY, or the daily Telegram summary.

- control includes all newly enrolled Phase 3 shadow fills
- spread keeps fills inside the existing group spread to stop ceiling
- eligible additionally requires a valid fixed 0.01 lot and estimated dollar
  loss within 0.5% of configured demo equity
- extra is the eligible subset with recorded baseline_open equal to zero

Only M5 audit closures known before the report cutoff enter results. Counts
for unresolved and pending observations remain visible. Changes in cohort
composition and overlapping trades can bias comparisons. These are simulated
R results under the audit fill model, not realized USD returns.

## Contract data

V3_PAPER_USD_TICK_SPECS uses the existing symbol-keyed JSON mapping. Each
symbol needs numeric tick_size, usd_loss_per_tick_one_lot,
usd_profit_per_tick_one_lot, minimum_lot and lot_step. Tick sizes must match
the stored price scale. Use account-specific verified values and recheck
conversion rates when they change. Missing or incomplete data stays UNKNOWN.
No spread markup is added to an already executable bid or ask. Estimated
friction is applied once. Gaps and fees can make actual risk exceed the model.

## Review

Freeze the rules before observing results. Review 20 certain closures, then
20 opened strictly after that window, then an independent 100 opened strictly
after the second boundary. The percentage goal means more than 70 wins per
100 certain closes, counting breakevens in the denominator. Check mean R,
profit factor, drawdown, extra trade expectancy and nominal Wilson interval.
Dependence across trades can make the interval too narrow. There is no
automatic promotion. Use a fresh version for a new rule.
