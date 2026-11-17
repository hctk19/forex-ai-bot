# V3 agent peer feedback and forward experiments

## What is active
Seven deterministic Python evaluators plus a supervisor. They are not eight
independent language models. No paid model, new API key, self-modifying code or
broker order API is introduced. Confidence remains a heuristic score, not a
calibrated win probability.

| Role | Evidence and collaboration |
|---|---|
|market_scanner|Validates current data; tells strategy to wait when unusable.|
|strategy|Checks levels/regime/trend; receives news and outcome critiques and proposes fixed filter experiments.|
|macro_news|Vetoes uncovered or risky calendar conditions; sends the reason to strategy.|
|execution|Checks costs/entry distances and sends stop/ATR evidence to risk.|
|risk_manager|Checks RR/size; tells supervisor that no risk increase or automatic policy promotion is permitted.|
|trade_manager|Enforces portfolio limits and instructs performance to separate resolved/open/ambiguous outcomes.|
|performance|Uses matched symbol+side+regime outcomes to flag negative cohorts; small samples never authorize a rule change.|
|supervisor|Resolves peer reports with existing vetoes intact and records the eight-role collaboration trace.|

Independent reports, directed peer messages and supervisor resolution are kept
in review_json and v3_agent_team_sessions (last 1000 sessions). Original accepted
trade reviews remain attached to their trade records. Global performance and
matched cohort sample/mean R feed the next candidate.

## Forward lab
Only newly admitted reference-demo positions enter the lab. Existing trades are
not backfilled. Each lane is an independent portfolio with its own paper
journal, five-position cap, cooldown and unchanged sizing:
- baseline: current admitted candidates;
- confidence_72: additionally requires score >=72;
- stop_atr_125: additionally requires original stop distance >=1.25 ATR.

The latter filters entry eligibility; it does not widen an existing stop.
Lane databases are v3_team_baseline.db, v3_team_confidence_72.db and
v3_team_stop_atr_125.db beside the main database. They never send Telegram.
Completed M5 observations advance both the original journal and existing lab
journals. Partial exits, conservative gap stops and ambiguity semantics are
shared. The position notebook includes the comparison report.

Each compared lane requires >=40 resolved outcomes; the first 20 are excluded
from the exploratory comparison. A positive subsequent mean above baseline by
>0.1R produces only REQUIRES_NEW_FORWARD_VALIDATION. Selection, different
portfolio occupancy and unresolved trades can bias comparisons. No policy is
automatically activated and no profitability is established. Further unseen
forward data and review are required. Assumed costs remain unverified.

## Existing guarantees
No final AI approval is restored. No historical losses are erased. Four-hour
expiry stays removed. Same-symbol directional cooldown and freshness checks
remain active. Lab errors are logged separately and do not disable baseline
tracking. Real-money trading remains unavailable.
