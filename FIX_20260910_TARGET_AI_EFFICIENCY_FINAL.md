# Forex AI Analyst V2 — Target/Stop Truth + Trade-AI Efficiency Final (2026-09-10)

## Runtime diagnosis used
The 2026-09-10 runtime log showed that the difficult markets were no longer failing because data routes were dead. WTI had a strict 100 alignment / strong confirmation setup but no real target that satisfied the unchanged 1.15 minimum RR. US30 had no defendable real target in the trade direction. NATGAS had no defendable structural stop for that scan. These safety outcomes are intentionally preserved; this patch does not fabricate targets or stops.

The same runtime also showed OpenAI daily output usage reaching 75,382 / 75,000 after only 51 daily calls. Trade-AI responses were therefore too expensive for the configured daily output budget.

## Changes

### 1. Compact Trade-AI evidence payload
`market_analyst/trade_ai.py`
- Added recursively bounded review evidence via `_compact_review_value`.
- Strong-confirmation `MACRO_EXECUTION_ONLY` candidates no longer resend the full technical/structure tree that deterministic gates already accepted.
- Economic calendar and macro arrays are bounded, long strings are shortened, and repeated reason/data-quality payloads are reduced.
- Cache semantics and deterministic trade levels remain unchanged.

### 2. Shorter final-review prompt
- Preserves all safety contracts: no invented news/levels, no changed Entry/SL/TP, explicit three-way APPROVE / WAIT_RETEST / REJECT contract, final IG execution gate, macro/event/correlation/data/session vetoes.
- Requires concise one-sentence text fields and at most three warnings.
- Strong-confirmation lane remains macro/execution-only so AI cannot recreate already-passed technical hard gates.

### 3. Lower default Trade-AI output ceiling
- `OPENAI_TRADE_MAX_OUTPUT_TOKENS_PER_CALL` default changed from `2500` to `1600`.
- This is intended to reduce daily output-budget consumption while preserving the strict JSON schema.
- If Render explicitly sets this environment variable, the Render value overrides the code default.

### 4. Correct budget-block diagnosis
- `OpenAIBudgetBlocked` is now reported as `AI_REVIEW_BUDGET_BLOCKED: ...` in the review reason instead of falsely claiming the OpenAI service could not be reached.
- Non-budget API failures still use the real service-unavailable wording.

### 5. Target/stop safety preserved
No rule was added that fabricates a target or stop. Existing RR-retest and target-breakout watch mechanisms remain intact. Minimum RR remains 1.15. Real market-state, price-action, manipulation, event/macro and live-execution blocks remain intact.

## Tests
`800 passed` on the full suite.

New regression coverage: `tests/test_target_ai_efficiency_20260910.py`.
