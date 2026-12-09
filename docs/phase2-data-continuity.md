# Phase 2 — M5 and M15 continuity

## Evidence from the pre-#79 report

The supplied 327 strategy rejections break down into 157 M15 gap checks, 136 M5 gap checks, 24 stale M15 checks and 10 stale M5 checks. These are evaluation counts. One missing candle can block successive evaluations, and a healthy recent scan does not guarantee uninterrupted candle history.

- At 02:02 TSİ on 8 December, the GBP/SEK M5 price request hit the application's local read budget before receiving an HTTP response. EUR/NOK, EUR/NZD, EUR/SEK and GBP/AUD had the same evidence at 03:39 TSİ. XAU/USD M15, NATGAS M5/M15 and GER40 M5 also hit this guard around 02:01–02:02 TSİ on 9 December. This confirms some deferred requests. It cannot attribute all 327 rejections or establish a broker outage.
- At 04:06, 04:10 and 04:15 TSİ on 9 December, the BRENT repair log still reported an M5 gap after an attempt. At 07:26 TSİ, the availability report had 9 misses across 240 confirmed-open BRENT scans, 17 broker-closed observations and a last recovery interval of 2,677 seconds. These are scan statistics. The particular cause of that M5 gap is unresolved.
- The HK50 repair log at 02:42 TSİ on 9 December showed an unresolved M15 gap after two network attempts. This identifies the failed stage. It does not distinguish a missing broker row, a network failure or a missing input for local aggregation. Existing exact aggregation can produce an M15 bar only when all three completed M5 bars are available.
- Attribution for the entire historical window would require raw request results or candle-level evidence linked to each expected timestamp. There are also sampled states for confirmed broker closure and unknown status. They should retain their own categories.

## Measurement

Enable `PAPER_CANDLE_CONTINUITY_ENABLED=true` in the paper service to collect evidence without additional provider requests or any changes to entry decisions. The SQLite table is created on first write. Its key is symbol, timeframe and UTC candle opening time. The daily grouping uses the closing date in Europe/Istanbul.

For each evaluated asset, the latest candle whose closure precedes the evaluation time by at least 60 seconds is checked against validated closed series timestamps. The open/closed broker observation must be within 120 seconds of the asset evaluation time. Counts are based on sampled slots. Skipped scans, unsampled slots, quiet hours and weekends are not extrapolated. Market status is a nearby observation and does not attest to the full interval.

The continuity percentage is present at first verifiable open check divided by present plus missing at first verifiable open check. The report includes the denominator, closed and unverified counts, original misses, exact timestamp recoveries and unresolved misses. A later candle cannot stand in for a missing one. Recovery is observable within the retained validated series tail, and the measurement is not an exact provider arrival timestamp. The preceding seven Istanbul dates plus today are retained. Opening epochs and reasons appear in `PAPER_CANDLE_SLOT`, and observed recoveries in `PAPER_CANDLE_RECOVERED`. The existing data-health report gains daily M5/M15 rows when enabled. Query `candle_continuity.daily(db_path, "YYYY-MM-DD")` for a retained day.

Example, synthetic, one symbol on M5:

| Tested | First-check present | First-check missing | Recovered | Unresolved | Continuity |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 2 | 1 | 1 | 1 | 0 | 50% |

## Proposed follow-up

First collect a full active paper day. Correlate misses by symbol, timeframe and timestamp with request results and separate deferred local budget, provider HTTP responses, network failures and incomplete aggregation input. If those data reproduce the post-quiet budget burst, trial a paced, oldest-missing-first repair queue within the existing limit, as a separate change. Prioritize M5 where M15 depends on it. Measure recovered slots and first-check continuity against this baseline before changing retry policy.
