# Family confirmation experiment and movement evidence

This is a forward-only PAPER experiment. It does not replace the main entry strategy or generate candidates that main analysis rejected. Fixed hypotheses:

| Family | Additional entry confirmation |
|---|---|
| Forex | Completed M5 breakout, retest of previous close within 0.1 ATR, directional body, extension <= 1 ATR |
| Metals | Completed M5 breakout, body >= 55% of range, close-side rejection wick <= 25%, extension <= 0.8 ATR |
| Energy | Two directional completed M5 bodies, breakout, body >= 50%, last range <= 1.5 ATR |
| Indices | Completed M5 breakout in the M15 two-close direction, extension <= 1 ATR |

The lane uses the same reference entry price, stops, targets and existing risk/cost guards, in its own v3_team_family_confirmation_v1.db. These thresholds are unvalidated hypotheses, not optimized settings or win probabilities. /deneyler reports results. No experiment sends Telegram entry notices or broker orders. No automatic promotion.

Main and experimental journals capture observed price excursions and measurement coverage. /hareketler lists the last ten paper positions. Excursions are favorable/adverse price movement divided by initial simulated risk, not realized profit. Terminal-bar extremes are excluded because candle data cannot establish whether they preceded the exit. Metrics can be lower than full tick-based MFE/MAE. Partial exits do not make these exposure-adjusted P&L metrics. Missing history stays unknown; old closed positions are not backfilled.

At entry, the reference path saves recent completed M5/M15/H1 candles and available trend-alignment fields. The journal saves the prior three entries for the same symbol and side. The position notebook retains this evidence. Real costs, execution and causal explanations remain unverified.

Commands: /durum, /pozisyonlar, /piyasalar, /veri, /ajanlar, /adaylar, /kayiplar, /deneyler, /hareketler. After deployment verify fresh command replies separately from GitHub CI.
