# 2026-09-08 Post-Deploy Commodity + OpenAI Final Fix

Latest post-deploy log showed two remaining production issues:
- OpenAI daily budget still reached 30/30 after 22 scans (15 Web Research + 14 Trade AI + 1 News AI).
- XAU/XAG/WTI/BRENT/NATGAS had fresh M5/M15/H1/W1 but D1 + H4 were unavailable, causing DATA_UNAVAILABLE.

Fixes:
1. Commodity D1/H4 context optional for scalp/intraday:
   - M5 + M15 + H1 remain mandatory.
   - W1 remains required context.
   - If only D1 and/or H4 are unavailable, analysis continues.
   - No candles are fabricated.
   - New markers: COMMODITY_D1_H4_CONTEXT_OPTIONAL and READY_D1_H4_CONTEXT_OPTIONAL.

2. OpenAI efficiency:
   Set on Render:
   AI_WEB_RESEARCH_REQUIRED=false
   AI_WEB_RESEARCH_FOR_A=false
   AI_WEB_RESEARCH_FOR_A_PLUS=false
   AI_WEB_RESEARCH_REQUIRED_FOR_A=false

   Trade AI remains enabled and becomes the single final OpenAI call for A/A+ finalists.
   Existing news/macro evidence continues to be included in final Trade AI review.
   Web Research remains available and can be re-enabled explicitly.

3. Unchanged:
   - Minimum RR
   - trend/structure/price-action gates
   - stop/target validation
   - safety gates
   - no forced commodity signal generation
   - no stale/fabricated M5/M15 acceptance

Tests:
- Focused suite: 108 passed
- Main regression: 787 passed
- Runtime budget: 2 passed
- Total: 789 passed
