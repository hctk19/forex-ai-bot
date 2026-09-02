# Capital Protection Patch — 2026-09-01

This release is a safety reset after the reported account drawdown from 480 USD
to 250 USD.

## Active policy

- Forced daily quota promotion is disabled. A stale Render setting cannot revive
  it unless capital protection is explicitly turned off.
- All 48 instruments remain active and are evaluated every scan.
- Only A+ candidates with at least 68% deterministic confidence are eligible.
- Current web research and final AI approval are required.
- AI `REJECT`, `NO_OPINION`, unavailable service, or budget failure blocks the
  signal.
- A real IG bid/ask execution quote is required. Manual completed-M5 fallback is
  rejected for FX and indices in capital protection mode.
- XAU/USD, XAG/USD, WTI, BRENT, and NATGAS may use the audited delayed-IG
  completed-M5 path when the candle is fresh, the market is open, entry/RR
  checks pass, and the user manually verifies current IG price and spread.
- NAS100, SPX500, US30, GER40, and UK100 may use their stricter audited index
  completed-M5 path (strict trend, strong confirmation, confidence >= 70, and
  AI approval) with mandatory manual price/spread verification.
- Scarce AI/web review capacity prioritizes metals, energy, and indices before
  Forex; this changes review order only and never promotes an invalid setup.
- There is no daily signal target or maximum. Every qualifying candidate may proceed.
- Multiple qualifying candidates in one scan receive separate AI/web reviews.
- Two consecutive realized losses trigger a 48-hour pause.
- The strict strategy is stopped if its latest eight resolved 4h outcomes have
  a win rate below 40%.
- Risk is dynamic: 0.50% cautious, 0.75% standard, or 1.00% select, based on
  deterministic confidence, AI confidence, confirmation strength, and regime.
- No fixed account balance or dollar-risk assumption is embedded in messages.

## Required Render environment

Use the values included in `.env.example`, especially:

```text
CAPITAL_PROTECTION_MODE=true
CAPITAL_PROTECTION_PAPER_ONLY=false
CAPITAL_PROTECTION_STRATEGY_VERSION=strict-v1-20260901
CAPITAL_PROTECTION_MIN_CONFIDENCE=68
CAPITAL_PROTECTION_ALLOW_DELAYED_COMMODITY_M5=true
CAPITAL_PROTECTION_ALLOW_DELAYED_INDEX_M5=true
CAPITAL_PROTECTION_OPPORTUNITY_PRIORITY_ENABLED=true
CAPITAL_PROTECTION_BASE_RISK_PERCENT=0.50
CAPITAL_PROTECTION_STANDARD_RISK_PERCENT=0.75
CAPITAL_PROTECTION_TOP_RISK_PERCENT=1.00
CAPITAL_PROTECTION_PERFORMANCE_GUARD_ENABLED=true
CAPITAL_PROTECTION_PERFORMANCE_WINDOW=8
CAPITAL_PROTECTION_MIN_WIN_RATE=40
FORCED_DAILY_SIGNAL_QUOTA_ENABLED=false
OPENAI_FEATURES_ENABLED=true
AI_TRADE_REVIEW_REQUIRED=true
AI_WEB_RESEARCH_ENABLED=true
AI_WEB_RESEARCH_REQUIRED=true
MAX_CONSECUTIVE_LOSSES=2
LOSS_STREAK_PAUSE_HOURS=48
```

Setting paper-only mode changes only the Telegram warning; it never relaxes
deterministic, AI, web, live-price, RR, stop, or performance gates.
