# Intraday throughput + controlled AI patch — 2026-09-03

- Keeps configured minimum RR unchanged.
- Expands micro-target bypass only across compact M5/M15 clusters; H1/H4/D1/W1 barriers are never skipped.
- Adds an intraday trend hierarchy: H1+M15 agreement with H4 aligned/neutral can continue despite D1/W1 context disagreement, but downstream confirmation/RR/execution and AI review remain mandatory.
- Capital-protection candidate quality thresholds are unchanged: no lower-quality promotion is introduced.
- Existing OpenAI per-scan/day call and token guardrails remain unchanged, so candidate throughput does not remove cost caps.
