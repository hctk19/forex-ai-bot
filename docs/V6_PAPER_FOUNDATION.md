# V6.0–V6.2 PAPER foundation — 2026-12-30

No strategy thresholds, position limits, risk fraction, broker order routing,
paid providers, or existing historical outcomes are changed. New controls
remain PAPER only. Baseline at 03:57 TSİ: 77 certain main PAPER closures,
24.68% wins, -13.6845R, PF 0.7648, 3 ambiguous, costs not fully verified.

## V6.0
V6_MAIN_AUDIT classifies every historical row. HISTORICAL_MODEL_ONLY means no
independent stored fill evidence; MODEL_RECONCILED checks recorded observed-model
fill against ledger R, not broker settlement. INCONSISTENT requires review.
UNRESOLVED includes open/ambiguous records. V6_FILL evidence captures the actual
model fill used from the observed candle and source, without backfilling history.
V6_SHADOW_AUDIT separates lanes, states, unknown risks and concentration in the
two best symbols and WTI/BRENT. No automatic promotion. Complete historical
price-path verification still needs independently available broker candles/ticks.

## V6.1
V6_CONTRACT_COVERAGE reports configured shape only, invalid and missing symbols.
Missing specs remain UNKNOWN. Fresh FX conversions are as-of the candidate
quote, with a five-minute bounded cache; a later quote cannot overwrite the
earlier eligible one. No extra REST call is added. Static configured risk
and verified demo contract are distinct from public indicative scenarios.

On a connected IG MT5 USD DEMO account only, compile/run tools/PaperSpecV51.mq5
as a script. It reads symbol metadata and creates PaperSpecV51.csv under
MQL5/Files; it does not place trades. Inspect missing symbols and convert:

    python -m tools.import_paper_spec PaperSpecV51.csv
    python -m tools.import_paper_spec PaperSpecV51.csv --contracts-only

The second output is the value for Render PAPER_V51_MT5_CONTRACTS, NOT the
outer report containing contracts/review. Never invent tick values; ensure
correct demo account, contract symbols, price family and currencies. Public
scenarios cannot qualify a trade. No account export is bundled or assumed.

## V6.2
Delayed/unknown PRICE ticks cannot seed canonical fallback bars. CHART and REST
historical paths remain; existing historical bars are NOT retroactively deleted.
Reordered PRICE updates cannot overwrite a newer quote. Delay transitions
discard pending tick aggregation so realtime bars cannot contain prior delayed
ticks. Daily bounded replay capture now also includes Forex; this is sampled
diagnostics, not a complete candidate feature store or full tick archive.
Observe data gap rates and throughput after deployment; no speed gain claimed.

## Verification
Run pytest tests/test_v6_integrity.py and the full offline CI. Inspect Render
V6_MAIN_AUDIT, V6_SHADOW_AUDIT, V6_CONTRACT_COVERAGE and current PAPER mode.
A successful deploy is operational evidence, not positive expectancy.
