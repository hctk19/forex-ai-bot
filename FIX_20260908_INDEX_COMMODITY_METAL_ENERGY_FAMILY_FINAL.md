# 2026-09-08 Index + Commodity/Metal/Energy Family Final Fix

Production log reviewed: Yapıştırılan markdown(20260908-180857).md

## Confirmed production findings
- XAU/USD, XAG/USD, WTI, BRENT and NATGAS commodity D1/H4 optional-context recovery is active; latest runtime shows usable=true when only D1 is unavailable.
- XAU/USD reached a real SELL candidate (confidence 74) and was blocked by MANIPULATION_REGIME. That safety block is intentionally preserved.
- NAS100/US30/SPX500 index stream is connected and IG dealing state reports DEAL/open, while IG historical allowance can be circuit-open and persistent IG M5 warmup can be below 260 rows.
- Yahoo can still provide real fresh M5/M15/H1 analysis history during that warmup.
- A metadata inconsistency existed for index resampled series: derived freshness could use Yahoo session truth even when IG stream explicitly reported the CFD as open.
- Index snapshot builder treated any provider H4 outage as fatal before optional-context policy could evaluate it.

## Fixes
1. Index stream market truth bridge
   - For derived/resampled index series, freshness market_open now uses IG stream new_entry_allowed when a connected IG price stream is available.
   - Yahoo session truth remains fallback only when IG stream state is unavailable.
   - No delayed IG price is represented as a live execution quote.

2. Index H4 optional context
   - New default: INDEX_H4_CONTEXT_OPTIONAL=true.
   - M5 + M15 + H1 remain mandatory primary/near-context data.
   - D1 + W1 remain real higher-timeframe context.
   - Only H4 provider outage can be ignored by this path.
   - No missing H4 candle is fabricated.
   - Runtime marker: INDEX_H4_CONTEXT_OPTIONAL | action=ANALYZE_WITHOUT_H4.

3. Index snapshot outage collection
   - Runner now collects index MarketDataUnavailable errors in the same bounded way used by commodities before deciding whether the missing timeframe is explicitly optional.
   - Non-optional missing data still raises and blocks analysis.

4. Preserved commodity behavior
   - COMMODITY_D1_H4_CONTEXT_OPTIONAL remains active.
   - XAU/XAG/WTI/BRENT/NATGAS continue to require real M5/M15/H1 and real context according to existing policy.
   - Price-family normalization/integrity checks remain unchanged.

## Safety unchanged
- MANIPULATION_REGIME hard block unchanged.
- Trend, structure, price action, stop, target, RR, execution distance, quality, confirmation and AI veto logic unchanged.
- Minimum RR unchanged.
- No quota forcing.
- No fabricated candles.
- Commodity/index priority does not manufacture BUY/SELL direction.

## Validation
- Focused family/throughput/provider/AI suite: 75 passed.
- Full repository test suite: 791 passed.
