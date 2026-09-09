# 2026-09-09 All Pairs + Metals/Energy Runtime Final Fix

## Latest-log diagnosis
- 48 assets were analyzed with DATA_UNAVAILABLE=0.
- Primary current blockers were TREND_ALIGNMENT, NO_DIRECTION and MIN_RR, not missing market data.
- XAU/USD reached a real SELL candidate and was blocked by structured macro/news conflict.
- XAG/USD reached a real SELL candidate and was blocked by price-action contradiction.
- WTI/NATGAS were exposed to a provider-label bug: commodity reference source could be `5m kapanmış mum` while scalp routing only recognized strings starting with `M5`. This silently restored the asset profile RR (1.7/1.8) instead of the configured scalp floor.
- BRENT broker stream was in EDIT/no-new-entry state. Analytics still had fresh Yahoo candles; candidate diagnostics previously preferred analytical market_open metadata over execution tradability, making logs internally inconsistent.

## Runtime fixes
1. `decision.py`
   - Added `_is_m5_reference_source()`.
   - Recognizes both `M5 ...` and `5m ...` provider labels case-insensitively.
   - Scalp target/RR routing now applies consistently to FX, metals and energy whenever the actual execution reference is completed M5.
   - Safety gates, structural targets, stop validation, final AI and live-execution validation remain unchanged.

2. `app.py`
   - Candidate diagnostic `market_open` now prefers broker/router execution tradability when available, falling back to analytical freshness metadata only when broker state is unknown.
   - This removes misleading cases such as BRENT analytics showing open while IG dealing state is EDIT.

3. Tests
   - Added M5 reference-label regression coverage.
   - Updated authorized strategy hash for the intentional decision.py change.
   - Made one pre-existing freshness test relative-time stable.
   - Full suite: 792 passed.

## What was intentionally NOT weakened
- Trend alignment / no-direction gates.
- Price-action contradiction.
- Macro/news contradiction.
- Correlation hard blocks.
- Manipulation/unknown-regime safety.
- Structural stop/target validity.
- Final execution/broker tradability.
- AI veto/calibration rules.

The objective is to remove false infrastructure/configuration blocks, not manufacture BUY/SELL signals.
