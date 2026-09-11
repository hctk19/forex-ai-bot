# FIX 2026-09-11 — IG final quote REST fallback

## Runtime defect
A fully validated NAS100 SELL reached A+ / AI APPROVE / valid RR, but the final execution gate converted it to SETUP_WATCH because the last IG REST quote call raised IGUnavailable even though the IG PRICE stream remained connected, DEAL/new-entry allowed and fresh.

## Fix
- Added an explicit delayed IG PRICE-stream manual-reference path for audited index assets when the final IG REST quote endpoint is temporarily unavailable.
- The fallback never relabels delayed data as live and never claims the spread is verified.
- Eligibility remains fail-closed: index scope only, PRICE stream connected, delayed=true, dealing state allows new entry, fresh stream arrival, A/A+ setup, STRICT trend, STRONG_CONFIRMATION, AI APPROVE, configurable minimum AI/setup confidence, entry-band validation and minimum RR validation.
- Telegram output explicitly says the reference is delayed and current IG price/spread must be manually verified before entry.
- Closed/non-DEAL/stale/ineligible stream state still raises the original execution failure.

## Defaults
IG_DELAYED_INDEX_STREAM_FALLBACK_ENABLED=true
IG_DELAYED_INDEX_STREAM_MAX_AGE_SEC=15
IG_DELAYED_INDEX_STREAM_MIN_AI_CONFIDENCE=75
IG_DELAYED_INDEX_STREAM_MIN_SIGNAL_CONFIDENCE=52

## Tests
Focused regression set: 18 passed.
Full suite: 815 passed.
