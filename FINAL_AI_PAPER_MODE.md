# V3 usable reference demo

Production defaults:
- FINAL_AI_APPROVAL_ENABLED=false: final decision is made by deterministic agents.
- NEWS_AI_ENABLED=false: RSS and calendar work without paid semantic AI calls.
- V3_REFERENCE_DEMO_ENABLED=true: reference-price simulation; never broker orders.
- V3_DEMO_EQUITY=1000 unless explicitly configured: virtual risk-budget input only.

Reference demo uses a completed M5 candle whose close is no more than five minutes old.
It explicitly models spread at 0.04 ATR and slippage at 0.02 ATR, sizes in
DEMO_PRICE_UNIT (one virtual currency unit per price point), and marks costs
unverified. These quantities are NOT IG contracts or MT5 lots. It neither uses
nor pretends to know the user's actual account equity. Paper outcomes are model
results, not a broker execution record or a profitability guarantee.

Paper tracking has no four-hour expiry: it continues until TP/SL (or an
explicitly ambiguous intrabar outcome). Legacy EXPIRED records resume as
TRACKING with original levels and last processed candle preserved. No duplicate
opening notification is sent. TRACKING counts towards the five-position limit
and prevents another simulation in the same symbol. Opposing historical rows
already created under the old policy remain separate journal records.

New same-symbol, same-direction paper entries wait 180 minutes after the latest
entry or closure. Completed-candle reference prices, confidence, ATR, stop/ATR
and entry distance are retained for diagnosis. New terminal events explicitly
identify TP1, TP2, SL or SL_AFTER_TP1. Missing data is not proof of either outcome;
same-candle TP/SL ordering stays AMBIGUOUS. This change is an implementation
correction, not an optimized or validated profitable strategy.

The independent broker-verified paper path is still available by explicitly
setting V3_REFERENCE_DEMO_ENABLED=false. That path still requires current real
quotes, verified costs and V3_RISK_SNAPSHOT_PATH; it fails closed if unavailable.

The public weekly calendar is a fallback for unavailable FMP. It validates every
row, timezone and current-week coverage. FMP failure backs off for an hour;
public data is cached for five minutes. Unknown or uncovered calendars remain
WAIT; high-impact event windows still block. No calendar key or error URL is
logged. This is a public third-party calendar, not a guarantee of completeness.

The final gate retains hard safety blockers. Only confirmed target/watch timing
flags can be resolved deterministically, requiring >=64 confidence, >=1.5 RR,
>=90 alignment, >=80 dominant weight, <=10 opposing weight, confirmed directional
evidence and a higher-timeframe target. Other former AI exceptions still wait.
No final model approval or paid semantic news call is required by default.

TEST / PAPER Telegram notices identify reference assumptions and units.
Positions, WAIT reasons and delivery outcomes persist in the existing SQLite
database and v3_pozisyon_defteri.txt. Failed/uncertain sends are not called SENT;
notices older than two minutes are not delivered as current setups.
No broker-order API is present in the agent path.

Run 'python -m tools.demo_selfcheck' for an isolated synthetic agent/open/
delivery/TP-tracking/notebook check. Add --telegram to send ONE explicitly
SELFTEST-SYNTHETIC notice through the configured Telegram bot. The self-check
uses a temporary database and never pollutes production performance history.

Live checks must verify CALENDAR_STATUS, NEWS_INTERPRETATION_MODE,
REFERENCE_DEMO_MODE, FINAL_APPROVAL_MODE and actual Telegram delivery.
An external broker's empty/delayed data remains a reported external limitation;
reference mode avoids presenting it as executable data.


