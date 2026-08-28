# Target Breakout Watch + Retest

- Adds a persistent watch for a real near M5/M15 target that blocks an otherwise
  strict, strongly confirmed momentum setup on minimum RR.
- Registration requires confidence >=68, opposing MTF weight <=5, a
  strong-trend/breakout/expansion regime, no price-action contradiction, all
  earlier deterministic gates passed, and a farther real target that satisfies
  the unchanged configured minimum RR.
- A watched target is retired only after two consecutive completed M5 closes
  beyond an ATR buffer and a later, separate retest candle that holds the new
  side of the zone.
- Exactly one watched zone is retired at a time. Any next target remains real
  and can still block RR; H4/D1/W1 zones are never registered as micro watches.
- A stop breach, farther-target touch, or failed retest invalidates the watch.
- Confirmation only triggers a full deterministic re-analysis. Quality, AI,
  live IG price/spread/freshness/session and Telegram gates remain mandatory.
