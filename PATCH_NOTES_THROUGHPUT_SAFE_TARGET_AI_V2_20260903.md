# Throughput-safe target/AI v2 — 2026-09-03

- Expanded only low-timeframe micro target clustering: up to 4 M5/M15 barriers within 1.00 ATR.
- H1/H4/D1/W1 barriers remain authoritative and are never bypassed.
- Added a 6 ATR maximum selected-target distance after micro bypass to prevent manufactured remote RR.
- Slightly widened target-bypass eligibility for strong-confirmation setups; any bypass remains a mandatory AI-review soft flag.
- Added bounded support for the INTRADAY_H1_M15_HIERARCHY path when momentum/confirmation are strong.
- Minimum configured RR, stop validation, manipulation regime block, execution checks and AI budgets are unchanged.
