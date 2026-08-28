# Index Stream Market Truth + Delayed M5 Manual Execution

- IG stream `DLG_FLAG` is authoritative for index tradability even when the
  analytical candle fallback is Yahoo.
- Delayed IG quotes are never presented as live bid/ask or spread-verified.
- The persistent index M5/M15 analyzer contract now matches its documented
  260-candle warmup instead of inheriting Yahoo's 400-candle request.
- A delayed index can use a fresh completed IG M5 close only when IG allows a
  new entry and the deterministic setup is A/A+, confidence >=70, strict MTF,
  strong confirmation, normal RR-valid and an available APPROVE AI review.
- Telegram explicitly requires the current IG ticket price and spread to be
  checked manually before entry.
- Closed, stale, weak, non-strict, low-confidence and non-IG M5 cases remain
  blocked.
- Stream completed-candle age now measures from candle close rather than open,
  removing the misleading all-symbol stale count.
