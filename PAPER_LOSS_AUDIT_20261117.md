# Paper tracking and loss audit — 2026-11-17

## Production evidence before change
Read-only query joined v3_paper_trades with SENT v3_paper_notifications:
12 sent reference simulations; 8 SL, 1 TP (+1.9991R), 3 EXPIRED.
Resolved sample: 9; win rate 11.1%; total -6.0009R.
This is a small, unverified-cost paper sample, not broker performance.

Confirmed implementation gaps:
- Tracking stopped after four hours even when neither TP nor SL was observed.
- PAPER admission had no 180-minute directional cooldown.
- GBP/NZD BUY repeated ~35 minutes after the earlier SL; USD/CHF BUY
  repeated ~145 minutes after the earlier SL. Both repeats lost.
- Both HK50 entries accepted reference candles ~583 seconds after close.
- Original reviews retained decisions but not the full reference-entry evidence;
  the separate analyses table had no matching records for these paper entries.
- Modeled spread/stop ratios were ~2.7–4.0%; under these assumptions, this
  sample does not demonstrate that unusually large spread caused the losses.
  The implied stop distances were approximately 1–1.5 ATR.

## Retrospective price-path check
Yahoo M5 cache inspected independently from the journal. This is a diagnostic
cross-check, not proof of exact source continuity or intrabar execution.
MFE is raw favorable excursion divided by original stop distance, before costs.
The exit candle is included, so OHLC cannot prove intrabar ordering.

| Journal ID | Instrument | Minutes to close | Cached bars | Raw MFE/R | Journal net R |
|---|---|---:|---:|---:|---:|
|1|CHF/JPY SELL|20.2|4|-0.33|-1|
|2|EUR/GBP SELL|179.9|35|0.95|-1|
|4|GBP/NZD BUY|204.9|40|1.26|-1|
|5|USD/CHF BUY|40.0|7|-0.26|-1|
|8|GBP/USD SELL|155.2|31|1.27|-1|
|9|GBP/NZD BUY|29.8|5|-0.01|-1|
|10|USD/CHF BUY|40.2|8|0.02|-1|
|11|USD/SEK BUY|124.8|24|2.14|1.9991|
|12|HK50 SELL|10.3|unavailable|unknown|-1|

Two trades retraced after favorable movement above 1R. Others barely moved
favorably. A blanket wider stop or inverted direction is unsupported.
Nine closed trades cannot identify a stable profitable filter or establish
causation. Freshness and repeat admission safeguards address observed defects;
the winning USD/SEK also had a ~310-second-old reference and would be rejected
by the new 300-second rule. This is not a hindsight profit optimization.

## Changes
- Remove paper outcome expiry; continue observing completed M5 bars.
- Resume legacy EXPIRED records as active TRACKING without changing original
  entry/SL/TP, last processed bar, partial state or original review.
- Log resumption once. Never send a new opening notice for resumed records.
- TRACKING counts toward portfolio caps and blocks new same-symbol positions.
  Existing historical overlaps are tracked individually.
- Preserve ambiguous OHLC outcomes rather than invent TP/SL order.
- Apply 180-minute same-direction cooldown after the latest entry/closure.
- Reduce reference candle-close age ceiling from 600 to 300 seconds.
- Record reference candle time, close, age, ATR, confidence, quality, modeled
  entry, stop/ATR and entry distance. Costs remain explicitly assumed.
- Include explicit TP1/TP2/SL/SL_AFTER_TP1 in new terminal-event details.
- No broker order interface or final AI approval is enabled.

## Validation
GitHub Actions compiles production modules and runs the entire offline suite.
New regressions cover TP and SL after four hours, next-day partial exits,
idempotent migration, legacy/new same-symbol coexistence, directional cooldown,
freshness boundary, and persistence of diagnostic evidence.
Check PR #8 for the final exact head CI result and deployment state.
No historical losing record is deleted or rewritten as a winner.
