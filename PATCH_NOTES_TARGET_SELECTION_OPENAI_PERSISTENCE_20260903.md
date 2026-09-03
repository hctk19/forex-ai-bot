# Patch 2026-09-03 — Target Selection + OpenAI Budget Persistence

## 1) Controlled M5/M15 micro-target promotion
- Minimum RR thresholds are unchanged.
- Existing controlled M5 bypass remains.
- Exactly one weak, very-near M15 barrier may now be bypassed only when:
  - the decision layer already authorizes the controlled micro-target path,
  - the barrier strength is within the configured micro threshold,
  - the barrier is within the configured ATR distance,
  - the immediately following H1/H4/D1/W1 structural target satisfies the unchanged minimum RR,
  - there is no nearby same-side confluence that makes the barrier structurally meaningful.
- An M15 barrier can never be skipped merely to choose another M15 target farther away.
- H1/H4/D1/W1 barriers are never skipped.
- Existing breakout/retest confirmation behavior remains intact.

This addresses production cases where a tiny M5/M15 pivot produced RR ~0.1–0.3 while a valid higher-timeframe structural target had RR >= configured minimum.

## 2) OpenAI daily budget persistence
- `OpenAIUsageStore` now prefers existing `DATABASE_URL` PostgreSQL/Neon storage.
- Daily call and token counters therefore survive Render process restarts when PostgreSQL is configured.
- SQLite remains a safe fallback for local/dev operation.
- Startup logging now reports the actual OpenAI budget persistence backend.

## 3) Safety kept unchanged
- Minimum RR values were not lowered.
- Trend, structure, stop, confirmation, AI/web and execution hard gates were not removed.
- Strong higher-timeframe barriers remain authoritative.

## Verification
- Full test suite: 740 passed.
