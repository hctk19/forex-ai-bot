# 2026-09-08 OpenAI Daily Efficiency + Commodity Priority Fix

- Daily OpenAI budget day is keyed to `OPENAI_BUDGET_TIMEZONE` (default `Europe/Istanbul`) instead of Render host calendar day.
- Daily cap values are unchanged. Existing 30 calls / configured token caps remain hard limits.
- Ordinary A finalists no longer spend a separate current-web call by default. They still receive final Trade AI using existing deterministic/news/macro context. Set `AI_WEB_RESEARCH_FOR_A=true` or `AI_WEB_RESEARCH_REQUIRED_FOR_A=true` to restore A web calls.
- A+ finalists retain current-web validation by default.
- Web and Trade AI cache defaults are extended to 1800 seconds to reduce repeated cost for materially repeated setups.
- When quality and confidence are equal, XAU/USD, XAG/USD, WTI, BRENT and NATGAS receive the AI slot before non-commodity candidates. This never bypasses deterministic, RR, safety, AI or live execution gates.
- No RR, stop, target, trend, structure, safety, cooldown, AI veto, or Telegram delivery gate was weakened.

Recommended env:

```
OPENAI_BUDGET_TIMEZONE=Europe/Istanbul
OPENAI_MAX_CALLS_PER_DAY=30
OPENAI_MAX_INPUT_TOKENS_PER_DAY=750000
OPENAI_MAX_OUTPUT_TOKENS_PER_DAY=75000
AI_WEB_RESEARCH_FOR_A=false
AI_WEB_RESEARCH_REQUIRED_FOR_A=false
AI_WEB_RESEARCH_CACHE_SEC=1800
AI_TRADE_REVIEW_CACHE_SEC=1800
```

Tests: 786 fast/regression + 2 heavy runtime passed.
