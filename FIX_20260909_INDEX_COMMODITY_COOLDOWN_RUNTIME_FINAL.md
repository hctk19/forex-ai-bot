# Forex AI Analyst V2 — Index + Commodity Runtime Recovery — 2026-09-09

## Scope
This patch is deliberately scoped to index/metal/energy starvation and IG auth retry behavior. The working FX direction path is not relaxed.

## Fixes

1. **Index/metal/energy M5+M15 direction recovery**
   - Applies only to `AssetClass.INDEX`, `AssetClass.METAL`, `AssetClass.ENERGY`.
   - When completed M5 and M15 agree and market structure agrees, a missing/stale H1 context no longer causes `NO_DIRECTION` by itself.
   - Controlled by `SCALP_FAMILY_M5_M15_DIRECTION_ENABLED=true` (default true).

2. **Strong-trend price-action AI bridge**
   - Applies only to index/metal/energy.
   - Requires STRICT trend path, >=95 alignment, zero opposing trend weight by default, confidence >=72, >=6 independent confirmations, momentum-compatible regime, matching technical direction, ADX >=30.
   - A bounded noisy price-action contradiction is routed to mandatory AI last-mile review rather than deterministic hard block.
   - Does **not** auto-approve a trade. Stop, target, minimum RR, execution distance, live execution and AI veto remain active.
   - Controlled by `SCALP_FAMILY_STRONG_TREND_PA_AI_BRIDGE=true` (default true).

3. **IG 401/403 authentication circuit**
   - After an IG auth 401/403, auth attempts are suppressed temporarily instead of being repeated for every symbol/timeframe.
   - Yahoo fallback proceeds immediately while the auth circuit is open.
   - Default cooldown: 300 seconds (`IG_AUTH_FAILURE_COOLDOWN_SEC=300`).
   - Adds `IG_AUTH_CIRCUIT_OPENED` and rate-limited `IG_AUTH_CIRCUIT_OPEN` diagnostics.

4. **Cooldown verification**
   - Existing persistent signal cooldown/atomic claim behavior is preserved and regression-tested.
   - Same-direction duplicate Telegram delivery remains blocked during `SYMBOL_SIGNAL_COOLDOWN_MINUTES`.
   - Opposite-direction reversal remains a materially new setup and is allowed through the full pipeline.

## Regression coverage
New tests verify:
- NAS100 can derive direction from M5+M15+structure during missing H1 context while EUR/NZD behavior is unchanged.
- WTI strong-trend price-action contradiction routes to AI review rather than auto approval/hard rejection.
- IG 403 opens an auth circuit and a forced second auth attempt does not hit the transport.

Full suite: **795 passed**.
