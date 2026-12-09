# Phase 4 — same entry, different exits

The `PAPER_PHASE4_MATCHED_ENABLED` flag starts a prospective cohort of new main PAPER entries. Existing exit trial rows retain their original provenance. Shadow entry cohorts such as Phase 3 continue separately. There is no policy promotion. Each Phase 4 arm inherits the same entry, direction, initial stop, original targets, friction and constant entry-half-spread convention.

| Arm | Existing, frozen exit policy |
| --- | --- |
| Baseline | Default paper stop and target handling |
| Partial at +1R | Take half at net +1R, keep the remainder at the existing target and move its stop to cost breakeven on subsequent candles. An existing closer target is preserved. |
| Breakeven at +1R | Move the stop to cost breakeven after a qualifying M5 bar, effective on the next bar. |
| ATR trail | After a confirmed close at net +1R, trail by 1.5 times entry ATR, effective on the next bar. |
| Progress stop | After six complete observed M5 candles, if peak net MFE is under +0.25R, the close is at or below −0.25R and there is room above the tighter stop, tighten to roughly −0.5R. |

The comparison counts separate baseline-vs-arm pairs and the common five-arm intersection. If either arm has unresolved intrabar order, a missing whole candle or a source switch before closure, the pair stays outside R totals. The partial entry candle remains unobserved. The MFE segments use baseline full pre-terminal candles only. Unknown paths are explicitly counted instead of classified as no progress. This limits conclusions about favorable excursion on the final candle and about intrabar path before the first full M5.

- Below +0.25R (example AUD/CAD +0.003R) primarily tests entry timing. An earlier stop can reduce some losses.
- +0.50R to below +1R (USD/JPY +0.50R and NATGAS +0.78R) tests whether the initial impulse continued and whether the target was too distant.
- At least +1R (WTI +2.37R) tests profit protection when favorable progress is given back.

Older production evidence, last available snapshot at 02:27 TSİ on 10 December: the common baseline, half at +1R, and breakeven arms had 12 closures (−12R, −6R, −8R). The ATR comparison had five matched closures (−5R both arms). The progress stop had four (−4R baseline versus −3.5R). All are small historical cohorts and are insufficient for changing the main exit policy.

`PAPER_PHASE4_MATCHED` includes prospective totals, pairwise and common sample sizes, pending/ambiguous/unavailable counts, and differences within measured baseline-loss segments. The first review starts at 20 matched closures. Independent later data are required before changing exit policy.
