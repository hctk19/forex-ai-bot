# Intraday AI target bridge — 2026-09-03

- Keeps the existing strict M5/M15 target bypass rules and all RR/SL floors unchanged.
- Allows the new INTRADAY_H1_M15_HIERARCHY path to request the same micro-target bypass only when confirmation is STRONG, regime/momentum/ADX are compatible, price action supports the direction, dominant weight is at least 50 and opposing HTF context is at most 50.
- Any actual micro-target bypass still adds TARGET_MICRO_ZONE_BYPASS_AI_REVIEW, so the trade must pass AI review before delivery.
- H1/H4/D1/W1 target barriers remain non-bypassable.
- OpenAI call/token limits are unchanged.
