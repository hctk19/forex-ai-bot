# Forex AI Analyst V2 — All Market Data Recovery Final (2026-09-07)

This patch is based on the 2026-09-07 production logs and keeps Forex strategy gates unchanged.

## Fixed

- M5 -> M15/H1/H4 canonical aggregation remains supported without candle fabrication.
- IG commodity price-family normalization remains allowlisted and bounded:
  - XAU/USD: 1x
  - XAG/USD: 0.01x
  - WTI: 0.01x
  - BRENT: 0.01x
  - NATGAS: 0.001x
- If IG CHART 5-minute candles become stale while the independent IG PRICE stream still produces real bid/offer ticks, a guarded fallback M5 builder now persists real tick-derived completed M5 candles.
  - CHART remains preferred.
  - The fallback activates only after CHART is stale.
  - No synthetic/gap-filled candles are created.
  - Dealing/session gates remain fail-closed for new entries.
- Index execution freshness now treats M5/M15 as the scalp execution truth. H1 is context and no longer blocks an otherwise fresh M5/M15 index candidate after deploy/session transitions.
- Commodity scalp snapshot can proceed when only H1/H4 context is unavailable, provided M5/M15 + D1/W1 are present. M5/M15 remain mandatory.
- Web/Trade AI strict JSON output headroom increased to avoid a successful OpenAI request ending as WEB_RESEARCH_UNAVAILABLE because the structured response hit the previous exact output cap.
  - Web default max output: 4500
  - Trade AI default max output: 2500
- Daily OpenAI limits are not increased by code. User-set 750000 input / 75000 output remains compatible.

## Safety retained

- No RR reduction.
- No trend/structure/price-action gate bypass.
- No stale M5/M15 acceptance for execution.
- No fake candles.
- No delayed/EDIT PRICE tick becomes a new-entry live reference merely because it can rebuild historical M5 candles.
- IG historical allowance circuit still fails closed and falls back through the existing router.

## Validation

- Focused market-data regressions: 87 passed.
- Full fast/regression suite: 786 passed.
- 52-asset runtime/budget suite: 2 passed.
- Total: 788 passed.
