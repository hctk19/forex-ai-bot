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

This is a **separate paper-only evaluation API**, not yet wired into `app.py`'s live signal loop. It does not solve the prior AI review gate by silently bypassing it. The existing live pipeline is unchanged. Real broker contract sizing, tick value, guaranteed quote freshness, calendar event verification, trade journal integration and out-of-sample results must be validated before considering production integration.

The risk agent's `contract_value_per_price_unit` must be provided by a verified instrument-specific broker contract definition. `max_units_unrounded` is not an order quantity. Thresholds are initial conservative research defaults, not evidence of profitability.
