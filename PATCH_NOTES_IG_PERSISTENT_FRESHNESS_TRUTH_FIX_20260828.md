# IG Persistent Index Freshness Truth Fix — 2026-08-28

## Problem

Index M5 candles selected from the persistent IG stream were labelled
`ig_persistent`, but the provider-label resolver treated that label as unknown
and silently routed freshness metadata to Yahoo.  The same candidate could
therefore be reported as `market_open=true` by IG dealing status while the
central execution gate received Yahoo's `data_fresh=false` verdict.

## Fix

- Resolve both `ig` and `ig_persistent` to the IG provider.
- Keep the selected candle family and its freshness/session authority aligned.
- Add a regression test proving Yahoo freshness is never called for an
  `ig_persistent` M5 series.

No scoring, minimum RR, stop-distance, AI approval, spread, live-price, or
Telegram-delivery threshold was relaxed.

## Verification

- Focused index route/freshness tests: 16 passed.
- Full suite: 668 passed.
