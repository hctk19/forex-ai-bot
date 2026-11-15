# Forex AI Analyst V3 — isolated multi-agent paper review

The package `market_analyst.agents` contains seven deterministic reviewers plus a supervisor (eight roles total). It makes **no OpenAI API requests**, sends **no Telegram messages**, and places **no broker orders**.

Example:

```python
from market_analyst.agents import review_candidate
from market_analyst.agents.core import Candidate

result = review_candidate(Candidate(
    symbol="EURUSD", side="BUY", entry=1.1, stop=1.095, target=1.111,
    bid=1.0999, ask=1.1001, regime="strong_trend", trend="bullish",
    news_status="verified_clear", equity=1000,
    contract_value_per_price_unit=100000, atr=0.002,
))
print(result)
```

Run tests: `python -m unittest discover -s tests -p 'test_v3_agents.py'`.

## Safety / integration status

The paper-only evaluation API is wired into `app.py` as a **read-only shadow observer**, controlled by `V3_SHADOW_AGENTS_ENABLED` (default `true`). It observes the final refreshed analysis before safety and AI review; its result cannot approve or change a V2 signal. It does not solve the prior AI review gate by silently bypassing it. The existing live pipeline is unchanged. Real broker contract sizing, tick value, guaranteed quote freshness, calendar event verification, trade journal integration and out-of-sample results must be validated before considering production integration.

The risk agent's `contract_value_per_price_unit` must be provided by a verified instrument-specific broker contract definition. `max_units_unrounded` is not an order quantity. Thresholds are initial conservative research defaults, not evidence of profitability.

## Shadow diagnostics

The bridge reads the production `regime`, H1 trend evidence, trade reference price and setup ATR. It rejects unknown, naive and future quote timestamps conservatively. It deliberately does not invent verified calendar clearance, equity or contract sizing: these remain blockers until trusted adapters exist.

- `V3_SHADOW_SKIPPED`: WAIT/NO_TRADE has no directional candidate; no agent approval is fabricated.
- `V3_SHADOW_REVIEW`: supervisor summary for a directional candidate.
- `V3_SHADOW_DECISIONS`: all seven individual findings and explicit false live/Telegram permissions.
- `V3_SHADOW_REVIEW_FAILED`: observer error isolated from the existing signal loop.

The trade-manager and performance roles are placeholders for paper monitoring and unverified performance; they do not manage positions or prove profitability. The eight roles are deterministic Python reviewers, not eight model/API workers. The existing mandatory AI review remains independent.

Run focused regressions: `python -m unittest discover -s tests -p 'test_v3*.py' -v`.
Run the complete suite: `python -m pytest -q tests`. The full GitHub Actions workflow installs dependencies and runs this suite without production secrets.
