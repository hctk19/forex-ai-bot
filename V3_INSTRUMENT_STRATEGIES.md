# Instrument-specific strategies and scoped news (instrument_v1)

48 explicit frozen profiles replace the four-family entry planner in the
production python main.py entry point. Each symbol has its own profile ID and
SHA-256 fingerprint, allowed models, exchange/session hours, ATR stop floor/
ceiling/buffer, breakout and pullback windows, efficiency/body/extension limits,
minimum net RR, currency exposure and news topics. The underlying mechanics are
shared; these are 48 configured research hypotheses, not 48 historically
optimized strategies or verified probabilities. The JSON manifest lists every
parameter without hiding family inheritance.

## Entries
- Trend pullback: H1 direction, M15 agreement/recovery, actual recent EMA touch
  and opposite candle, followed by a closed M5 reclaim/structure trigger.
- Break/retest: closed breakout, subsequent retest, hold and confirming trigger.
- Range reversal: confirmed M15/H1 pivot near a range edge, liquidity sweep and
  two closed reclaims. An opposing H1 trend must use the countertrend model.
- Countertrend reclaim: the market's actual opposing H1 direction is retained.
  Requires confirmed support/resistance, a preceding sweep, two closed reclaims,
  a trigger beyond the prior bar, low trend efficiency and H1 deceleration.
  A falling price by itself is not an entry. Symmetric short rules also apply.
- Indices also have opening-range break/retest. Other permitted models remain
  available during the local cash session, not only its first 210 minutes.
  US/Europe/Sydney DST and Tokyo/Hong Kong lunch are evaluated locally.
- NATGAS and selected thin Nordic/sterling crosses do not allow the
  falling-market reclaim model. Gold and silver have different stop/confirmation
  thresholds; WTI and Brent have different windows and supply drivers.
- Stops use real recent structure plus the instrument floor; targets use the
  nearest confirmed opposing pivot/extreme. A closer obstacle is never skipped
  merely to satisfy RR. Gaps, incomplete/future/stale or mixed-price candles veto.

## News
Global covered calendar remains required (high-impact +/-30 minutes, validation
age <=600 seconds). Instrument news is a separate required layer.
17 configured official RSS sources include central banks, EIA, NOAA, USGS and
SEC. Profiles route base/quote currencies plus group/symbol drivers:
- CAD/NOK also receive oil-sector context.
- Metals use bullion/mining/industrial-demand topics in addition to USD macro.
- Energy separates inventories/refineries/Brent supply/gas storage/weather.
- US indices have SEC/sector topics; non-US indices require at least one local
  currency source, rather than treating a Fed-only feed as local coverage.
- Recent relevant unscheduled risk terms veto new entries for 30 minutes.
  Headlines are NOT directional forecasts. A rate rise is not blindly mapped
  to BUY/SELL and arbitrary text cannot override strategy/risk agents.
- Every context includes article URL/time/role/topics, available and missing
  currency sources, original source validation time/deadline and input digest.
- No recent article after a successful feed check differs from an unavailable
  source. Currency coverage can be partial and missing currencies stay visible.
  HKMA does not supply complete mainland-China/PBoC coverage. Official RSS does
  not provide a comprehensive real-time earnings, OPEC, geopolitics, inventory
  or weather-surprise service. Topic routing is not proof all such events exist.
- Four bounded workers, 8-second request timeout, 2 MB/feed, persistent cache,
  480-second refresh, 600-second maximum verification age, provider Retry-After,
  and longer 403/404 backoff. Errors never refresh a source timestamp.
  Unavailable specialist feeds remain visible; there is no fabricated coverage.

## Eight communicating roles
Seven independent reports plus a deterministic supervisor:
1. market_scanner: validated market/quote input and freshness;
2. strategy: frozen profile fingerprint and full setup/reversal proof;
3. macro_news: covered calendar plus matching fresh scoped-news context;
4. execution: observed spread/drift plus actual quote-side stop/profile limits;
5. risk_manager: executable net RR and capped 0.5% virtual risk;
6. trade_manager: existing portfolio/group/symbol caps plus at most two existing
   FX positions in the same currency direction before rejecting another;
7. performance: exact symbol/side/version/regime/fill-model forward cohort;
8. supervisor: preserves all vetoes and records shared-evidence peer messages.

These are deterministic agents, not eight independent language models. No paid
LLM, final AI approval, code rewriting, automatic parameter tuning or policy
promotion is enabled. Improvement proposals require new forward validation.
No signal quota, lower data/news safety threshold or live broker order is added.

## Visibility and persistence
- /profiller: all 48 profiles, models, sessions, risk parameters and fingerprints.
- /haberler: feed health and latest per-instrument news/source coverage.
- /ajannotlari: agent findings, failed evidence and research actions.
- /nedenyok, /stratejiler, /pozisyonlar, /hareketler, /basari still apply.
- v3_pozisyon_defteri.txt includes the research notes and position events.
- Latest news uses one row per instrument; notes are upserted by
  day/symbol/model/agent/topic and retained 5 days. Trade/exit history is kept.
- Historical legacy/family positions keep being monitored; no synthetic
  retrospective evidence or results are inserted.
- New entries use identical-entry matched exit trials, separate from old
  unequal-selection legacy experiment portfolios.
- Replay tool selects the recorded engine and refuses a changed profile hash.

## Activation and rollback
main.py sets V3_INSTRUMENT_STRATEGIES_ENABLED=true only in its executable guard,
before main(); imports do not change process settings. An explicit false
restores the existing family planner. PAPER mode, the reference-demo opt-in,
existing group caps and final-AI-disabled setting remain required. No broker
account access or credentials are added. Rollback does not remove open positions.

## Validation
35 new offline tests cover all 48 profiles, symmetric continuation, proven
countertrend buy versus a fast decline/first-reclaim rejection, stale/future
data, closer targets, sessions/DST/lunch, news scope and direction neutrality,
source deadlines/digests, shocks, RSS HTML rejection, 429/restart caching,
seven reports plus supervisor, PAPER persistence/exit trials/research notebook,
authorization, profile proof, shared-currency exposure and quote-side stops.
Run the complete repository regression in CI before merging. Passing tests
establish software behavior, not trading profitability.
