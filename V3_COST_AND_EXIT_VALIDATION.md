# Observed costs and matched PAPER exits — 23 November 2026

This revision implements previously missing work. It does not claim an increased
win rate or replace paper history with synthetic successful results.

## Observed quotes
Every available scan snapshot samples cached IG PRICE evidence without making an
HTTP call per instrument. The quote includes bid/ask, provider timestamp, delay
status, market admission flag and a restricted display-unit conversion.
A candidate that passed its structural plan can request the existing IG quote
adapter once when no usable cached quote exists. There is no order endpoint.

Reject missing/crossed/nonfinite prices, naive timestamps, future or >30-second
quotes, market admission failure and incompatible price families. Only known
IG commodity conversions are allowed. No arbitrary rescaling or candle-derived
bid/ask is called observed data.

For usable evidence, PAPER enters at observed ask for BUY or bid for SELL.
A quote more than .5 ATR from the planned entry vetoes admission. All seven
reviewers and existing spread/net-RR/portfolio gates run on the updated prices.
Known delayed quotes are recorded but not applied to the current-entry model.
Unknown delay is explicitly labeled OBSERVED_SPREAD_DELAY_UNKNOWN; it never
becomes a verified real-time broker quote. Missing evidence remains clearly
REFERENCE_ASSUMED. Aggregate and matched-cohort statistics separate fill models.

Slippage remains an ATR stress assumption and commission is unknown (assumed
zero in the calculation). costs_verified is therefore always false for these
reference PAPER entries. Capturing bid/ask does not measure an actual broker fill.
Mid-candle exits on observed-spread entries use entry half-spread as a constant
future exit-spread assumption, not an observed future spread. Old records retain
their original accounting. Quote diagnostics expire after five days; trades do not.

## Matched exit experiments
Each newly admitted family strategy trade creates three rows transactionally,
keyed by its actual main-journal trade ID:
- baseline: existing TP1/TP2 and partial management.
- partial_1r: half exits at 1R after modeled friction (or an existing nearer TP);
  remaining position targets original final target. Cost-breakeven stop is active
  only from the subsequent candle.
- breakeven_1r: existing target management plus a cost-breakeven stop after
  a completed candle reaches 1R; protection applies only on subsequent candles.

Every arm shares entry, initial risk, friction, opening timestamp and future
candle stream. No arm has its own candidate filter, portfolio admission or
cooldown. Trials continue even after the main trade closes.
Duplicates/restarts do not apply partial exits twice.
If intrabar order could change the outcome, mark AMBIGUOUS rather than assume
a profitable path. Reports compare only IDs resolved in every arm, and expose
unmatched/open/ambiguous counts. Exclusion can still bias results; it is disclosed.
No old closed position receives a fabricated exit experiment.

Forty matched closures is an initial review threshold, not a guarantee of
statistical sufficiency. No trial automatically changes production parameters,
raises risk or sends an entry notification.

## Visibility and agent notes
- /maliyetler: latest available observed quote evidence and missing-source reasons.
- /cikislar: matched arm counts, wins/losses, R and paired R differences.
- /basari: main-journal fill-model segments as well as groups/versions.
- /kayiplar: adds actual setup and cost evidence without truncating it behind
  a long raw candle history.
- Position notebook includes cost evidence and matched-exit report.
- Peer feedback includes performance-to-strategy MATCHED_EXIT_COMPARISON and
  explicit retention of frozen policy.
- V3_QUOTE_COVERAGE / V3_ENTRY_COST_MODEL logs verify cost collection and entry basis.
- V3_MATCHED_EXIT_TRIALS / V3_OUTCOME_COUNTS logs expose real stored outcomes.
- V3_TRADE_AUDIT logs last six recorded losses once per new closure or restart:
  actual entry/stop/targets, side, timestamps, recorded exit and measured MFE/MAE.
  Unknown old excursions stay unknown; descriptive patterns are not causal proof.

PAPER only. Final AI approval remains disabled. Existing records and persistent
disk are preserved. The independent family entry rules are not loosened to
force signals or fitted to the two most recent losses.

## Bounded batch quote sampler
All 48 configured instruments are eligible for read-only IG /markets v2
SNAPSHOT_ONLY sampling (official maximum 50 epics). One batch is cached for
20 seconds; omitted instruments are never carried forward from an old batch.
Persistent discovery is reused; at most eight missing markets are searched per
five-minute window, with a rotating queue. Allowance failures pause batch retries for five
minutes. No extra streaming subscriptions or broker orders are created.

A known-delay fresh stream remains preferred. Missing quotes or UNKNOWN stream
delay can use the batch quote's own bid/offer, timestamp and snapshot.delayTime.
Only nonnegative numeric delayTime is accepted as provider delay evidence.
The documented epoch-millisecond updateTime is required; missing or wall-clock
timestamps remain unverified. Receipt time is never substituted.
Closed market vetoes survive absent/stale timestamps. Currency pip display
units (10000, JPY 100) are permitted only for authenticated batch source and
must match the snapshot's price family within 2 percent.

This is periodic quote coverage, not a continuously recorded tick tape.
Commission remains UNKNOWN and slippage ASSUMED_NOT_MEASURED. Actual slippage
requires timestamped broker execution reports; no orders are authorized.
A broker's advertised slippageFactor is not an actual fill measurement.
References: https://labs.ig.com/reference/markets.html and
https://labs.ig.com/streaming-api-reference.html .

## Actual IG time-only batch responses
Production /markets v2 returned HH:MM:SS despite the reference describing epoch
milliseconds. Such a clock alone remains unusable. The sampler makes one
additional read-only v4 GET for the same currency EPIC and requires a fresh
provider updateTimestampUTC. Only a zero or minus-one-hour conversion within
five seconds is accepted; there is no arbitrary fitted offset.
Batch dates are inferred from that independent provider UTC anchor, including
midnight rollover, and explicitly labelled DATE_INFERRED_FROM_V4_ANCHOR in
evidence and /maliyetler. Missing/old/mismatching anchors fail closed. This is
a disclosed date reconstruction, not an exact epoch furnished for every market.
Commission/slippage and future exit-spread assumptions remain unverified.
