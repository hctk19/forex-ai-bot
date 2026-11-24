# IG intraday feed recovery

Incident: XAU/USD continued receiving PRICE messages after DLG_FLAG became
UNKNOWN at 18:33 UTC on 2026-11-24. Its last persisted M5 remained 18:25.
The stream was connected, so reconnect-only recovery never ran. The v2 history
tail sometimes returned no usable completed bars. A large existing canonical
history also reduced gap repair to two requested points, regardless of gap size.

Changes:
- A missing/unknown dealing status remains unknown and cannot grant entry.
- If valid stream traffic continues but status stays unknown for at least
  60 seconds, request fresh PRICE/CHART snapshots on the same client/session.
- Also recover an active instrument whose completed candles remain stale
  after the normal initial warmup. One resubscription round at most per 600
  seconds, without repeated authentication.
- Discard partial tick-builder windows on subscription refresh/reconnect;
  never bridge a connection interruption into a fabricated complete interval.
- Expand real historical gap requests to the needed bounded window (max 60).
- If v2 intraday history contains no usable completed candles, try one bounded
  v3 UTC request (6-60 points). Parse only explicit snapshotTimeUTC, persist only
  completed bars. Existing canonical depth is re-read after the delta.
- Existing historical allowance circuits and budgets apply to both reads.
- Logs expose empty-tail UTC/local timestamps, response row counts, UTC
  recovery results, missing status fields and resubscription attempts, without
  session credentials or full provider responses.

No freshness, continuity, price-family, market-state, news, PAPER-risk or
execution guard is relaxed. Unknown/closed/delayed execution remains blocked.
No REST polling sample is labelled as a broker candle, no new live order API,
no broker credentials in the repository, no synthetic historical backfill.

Fifteen offline regressions cover real UTC fallback and forming-bar rejection,
empty/local-only responses, allowance limits, complete bounded gap requests,
lost status, stale candles, closed-market/initial-warmup behavior, cooldowns,
discarded partial windows, same-session SDK refresh and its maintenance hook.
Run the complete repository suite before deploying, then verify real closed
M5 availability in Render logs. Passing tests cannot guarantee provider uptime.

## Live integration follow-up
The commodity M5 router previously skipped all historical REST for a real
persistent store, so the UTC recovery capability must be called explicitly
after a stale/no-valid persistent candidate and before Yahoo. It now requests
one bounded explicit UTC from/to window per symbol/M5 boundary, sizes it to
the actual gap (6-60 points), respects allowance circuits, re-reads canonical
history, and applies the unchanged freshness/continuity/price-family checks.
Fresh persisted history still makes zero historical HTTP requests.
