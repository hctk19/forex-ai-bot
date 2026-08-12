# Forex AI Analyst V2

Manual-trading market analyst for forex, indices, metals, and energy. It never sends broker or MT5 orders.

## Run

1. Copy `.env.example` to `.env` and set `TWELVE_KEY`. Set `FMP_API_KEY` for the calendar and optional RSS/OpenAI/Telegram values.
2. Install dependencies: `pip install -r requirements.txt`
3. Run once: `RUN_ONCE=true python main.py`
4. Run continuously: `python main.py`

Render start command: `python main.py`

Telegram is disabled by default. Set `V2_TELEGRAM_ENABLED=true` only after checking output; only BUY and SELL analyses are sent.
