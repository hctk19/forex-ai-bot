# Scalp-native target routing — 2026-09-03

- Live M5-reference decisions now use scalp-native TP routing.
- M5 and M15 are the only primary TP sources for live scalp decisions.
- H1/H4 zones remain supporting context/intermediate-obstacle evidence and are never promoted to scalp TP1 solely for RR.
- Tiny M5/M15 micro pivots can be bypassed only when a later M5/M15 target satisfies the unchanged minimum RR and preceding low-timeframe barriers remain within configured micro limits.
- H1/H4 intermediate obstacles are surfaced in validation notes for AI/execution review.
- If no defendable M5/M15 RR target exists, the setup remains blocked even if an H1/H4 target would provide a large RR.
- Legacy H1-reference test/backtest paths retain prior behavior; runtime scalp routing is activated on M5 reference decisions.
