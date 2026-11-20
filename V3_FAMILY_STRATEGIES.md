# V3 family strategy revision — 21 November 2026

## Scope and activation
Production main() defaults V3_FAMILY_STRATEGIES_ENABLED=true alongside
V3_REFERENCE_DEMO_ENABLED=true and FINAL_AI_APPROVAL_ENABLED=false.
An explicit environment override is preserved. Setting the family switch false
restores the legacy paper gate. No order API is introduced.
The new finalization evaluates every available pending snapshot, even when
legacy analysis returns WAIT, NO_TRADE or quality B. Data acquisition and the
legacy analysis pass still run; a snapshot that fails that earlier pass is
reported unavailable and is not magically reconstructed by the new planner.

## Frozen hypotheses
These are new testable rules, not fitted parameters or proven improvements.
All plans require 32 completed M5/M15/H1 candles, fresh final candles, ordered
timestamps, intact recent intervals, valid OHLC and coherent price families.
All features use at most the last 96 closed bars per timeframe. ATR is the last
14 true ranges. Each reviewed plan retains those actual OHLC inputs, provider
names and a SHA-256 input digest for reproducible audits.

| Group | Setup | Stop | Target |
|---|---|---|---|
| Forex | H1/M15 aligned, H1 efficiency >= .25; M5 EMA8 pullback then closed break of previous candle | Last five M5 extremes + .15 ATR, floor .8 ATR, ceiling 2.5 ATR | Nearest confirmed opposing M15/H1 pivot or historical extreme; net RR >= max(1.6, profile floor) |
| Metals | Trend-aligned sweep/reclaim or breakout/retest; low-efficiency range permits extreme-band sweep reversal | Structure + .2 ATR, floor 1 ATR, ceiling 3 ATR | Observed opposing structure; net RR >= max(1.8, profile floor) |
| Energy | H1/M15 aligned, efficiency >= .3; previous close breaks 12-bar range and latest bar retests | Structure + .25 ATR, floor 1.2 ATR, ceiling 3.5 ATR | Observed opposing structure; net RR >= max(1.8, profile floor) |
| Indices | Exchange-local 30-minute opening range (all six M5 bars required), trend-aligned closed breakout/retest during first 210 minutes | Structure + .2 ATR, floor 1 ATR, ceiling 3 ATR | Observed opposing structure; net RR >= max(1.6, profile floor) |

NATGAS has stop floor 1.5 ATR, buffer .3 ATR, maximum candle range 1.6 ATR and
maximum close-to-close extension 1 ATR. Other instruments inherit their asset
profile and group parameters. This is not 48 individually optimized systems.
Index clocks use IANA exchange timezones, including DST. Holidays are not
maintained locally; fresh completed bars remain mandatory.
No observed target means WAIT. The nearest obstacle is never skipped just to
manufacture acceptable RR. Stops are never arbitrarily tightened to pass RR.
Large expansion candles, price chasing, incomplete opening ranges and inactive
sessions produce explicit WAIT reasons.

## Authority and admission
The seven deterministic reviewers plus supervisor remain active. Calendar
coverage and current news-source availability must be verified. High-impact
event windows veto entry. This revision does not introduce an LLM news opinion,
and news-source success alone does not prove that every news item was understood.
No AI review is silently counted as approved.
Portfolio maximum five, per-group limits, one position per symbol and 180-minute
directional cooldown stay enforced transactionally.
For the new strategy only, two most-recent same-side losses in that same version
pause re-entry until six hours after the last close.
There is no automatic parameter change, code generation, risk increase or
promotion based on small samples.

## Accounting and observability
Each new review/trade records family_v2_<group>, setup, structural evidence,
reference timestamp, ATR, assumed costs and seven findings. Old trades retain
legacy_v3 identity. Positions already open continue their original TP/SL plan.
Old outcomes and SQLite journals are retained.

- /basari: every retained main-journal result, overall, by group, version and
  instrument. Wins mean final net R > 0; losses mean net R < 0; breakeven is
  separate. Win rate excludes breakeven/open/ambiguous/expired/invalid records.
  A positive TP1 touch is not a win until the complete position resolves.
- /durum: adds exact overall wins/losses and rate.
- /stratejiler: activation, frozen parameters and latest per-instrument decisions.
- /hareketler: now includes final realized R as well as conservative MFE/MAE.
- Entry Telegram notices show strategy version and setup.
- v3_pozisyon_defteri.txt retains actual review JSON and entry evidence.
- V3_FAMILY_DECISION logs show version, setup, final decision and admission veto.

Legacy experiment DBs remain v3_team_<policy>.db. New strategy experiments use
v3_team_family_v2_<policy>.db, with completely separate counters/validation.
They observe the same future bars and never issue experimental Telegram notices.
Changing the main candidate stream does not rewrite the older baseline.
Main-journal reports do not add experiment portfolios a second time.

## Validation and limits
Offline tests cover both sides of all four families; stale/future/missing/gapped
and scale-mismatched data; nearest-target RR rejection; DST opening clocks;
the seven-role chain; legacy WAIT independence; isolated experiment storage;
transactional loss pause; versioned full-history success counts and read-only
Telegram reports. The user's 4 wins/15 losses example is a counting regression,
not a training dataset.
Captured plans can be replayed read-only with\npython -m tools.replay_family_plans /var/data/market_analyst.db --limit 100\n(adjust the state database path if configured differently). It checks the input\ndigest and regenerates the original entry/stop/target; it does not test future\nprofit or use post-entry candles.\nPassing unit tests proves software behavior, not future profitability.
Forward trades with known data/cost coverage are still needed. Reference prices
are completed M5 closes; spread .04 ATR and slippage .02 ATR are stress
assumptions. No executable broker fill or verified net broker profit is claimed.

## Cleanup
Removed empty, unimported placeholders ai_engine.py, database.py, performance.py.
Removed unreferenced root legacy analytics_engine.py, calendar_engine.py,
news_engine.py, risk_engine.py, trade_filter.py and trade_planner.py after scanning
all repository Python, documentation and workflow references.
Active market_analyst modules, research tools, tests, saved databases and trade
history are retained. Git history permits recovery of deleted source files.
New runtime databases/notebooks are ignored by git; existing tracked historical
databases are not deleted or modified by this revision.
