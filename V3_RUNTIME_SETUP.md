# V3 paper runtime

The eight deterministic roles remain read-only with respect to V2 live signals.
No broker order endpoint is called and mandatory AI review is unchanged.

## Connected components

- Calendar: the existing FMP request now reports whether the HTTP/JSON response
  was usable. Empty successful calendars differ from missing keys or failed
  requests. V3 requires coverage, freshness, recognized impact and a healthy news
  source before clearing calendar risk. High-impact events within +/-30 minutes
  block paper approval. Missing or malformed inputs remain unknown.
- Risk: `V3_RISK_SNAPSHOT_PATH` points to an operator-verified broker export outside
  Git. It must contain current account equity, account currency and instrument
  value per price unit in that SAME currency. Instrument quantity units must be
  explicitly IG_CONTRACT or MT5_LOT. No conversion is inferred from a ticker.
  Snapshot age is limited to 15 minutes. A read-only exporter must refresh it.
  This release does not retrieve broker account balances or contract specs.
  Optional Windows helper `tools/export_mt5_demo_risk.py` can now retrieve these
  from an already connected MT5 DEMO terminal; it refuses real accounts and has
  no order submission or account-login operations. The Render worker itself
  does not run MT5. Transfer the resulting private snapshot to the Render disk
  over your existing authenticated channel and refresh it before it expires.
- Sizing: maximum risk is 0.5% of configured equity; quantity rounds DOWN to the
  verified broker step. If the minimum exceeds the risk budget, reject. The
  resulting paper quantity is never an executable order instruction.
- Paper trades: the persistent state SQLite database stores `v3_paper_trades`.
  Only PAPER_CANDIDATE reviews open simulated positions. One open paper trade per
  symbol and five open positions globally. V2 Telegram signals are separate.
- Trade manager: completed M5 candles only, no pre-entry/lookahead candles; TP/SL
  simulation, 50% at TP1 when TP2 exists, stop to reference entry on subsequent
  bars. Gap stops use worse bar-open prices. Same-bar ambiguous outcomes are
  excluded. Unresolved trades expire after four hours without being called losses.
- Performance: sample, win rate, mean/total R, maximum drawdown in R, open,
  ambiguous and expired counts. Return estimates subtract configured slippage and
  extra execution costs. Candle-based execution remains an approximation; no
  intrabar path, financing history or real broker fills are available.
  These metrics are not an out-of-sample backtest or proof of live profitability.

## Broker-export schema

Create a private JSON file and point `V3_RISK_SNAPSHOT_PATH` at it. All values must
come from your broker/account export. Do not copy example prices or contract sizes.

Root keys: `verified` (true only after operator verification), `source`,
`observed_at` (timezone-aware ISO), `equity`, `account_currency`, `instruments`.
Each instrument is keyed by exact bot symbol, e.g. EUR/USD, and requires:
`verified`, `source`, `observed_at`, `value_currency`, `value_per_price_unit`,
`quantity_unit`, `quantity_step`, `minimum_quantity`, `maximum_quantity`,
`estimated_slippage`, `extra_cost_price_units`, `costs_verified`.
Costs are nonnegative in instrument PRICE units, with fees converted explicitly
before export. No account IDs, API credentials or balances belong in Git.

Without a usable export, V3 reports RISK_SNAPSHOT_NOT_CONFIGURED or
RISK_SNAPSHOT_INVALID_OR_STALE and cannot open a paper position. FMP_API_KEY and
configured healthy news feeds are independently required for news clearance.
No provider subscription or paid API credit is purchased by this release.

### Windows demo exporter

Install the official `MetaTrader5` Python package on the Windows host (not on
Render). Create a private configuration mapping exact bot symbols to exact MT5
broker symbols with explicitly verified slippage/fees and price-family mapping.
Then run `python tools/export_mt5_demo_risk.py --config PRIVATE_CONFIG --output PRIVATE_SNAPSHOT`.
The output deliberately excludes account ID, server, password and API keys.
Sizing is labeled MT5_LOT. A price-family/scale check against the bot quote is
mandatory before V3 consumes MT5 data. Cost estimates and authenticated transfer
configuration cannot be inferred and must be provided by the account operator.

## Diagnostics and tests

### Readable position notebook

The tracking agent writes `v3_pozisyon_defteri.txt` beside the persistent state
database (normally `/var/data/v3_pozisyon_defteri.txt`). It is UTF-8 with a BOM
for Windows Notepad. Override only with `V3_POSITION_NOTEBOOK_PATH` if necessary.
The notebook is regenerated atomically at startup and after each scan; do not
use it for manual notes because the generated view is replaced.

It shows open paper positions, entry/original/current SL, TP1/TP2, paper quantity
and unit, partial exits, close/expiry/ambiguous outcomes, estimated R, recent
tracking events and rejected-agent candidate reasons. All timestamps are labeled
UTC. SQLite remains the persistent source of truth. No broker position is
inferred from a signal. An empty journal explicitly says there are no paper
positions, rather than populating fake trades. Never commit the runtime notebook
or private risk snapshots to GitHub. Export failures cannot delete journal data.

Look for V3_RUNTIME, V3_INPUT_STATUS, V3_PAPER_JOURNAL,
V3_PAPER_PERFORMANCE and V3_SHADOW_DECISIONS. Missing data is a blocker, not clear.

`python -m unittest discover -s tests -p 'test_v3*.py' -v`

`python -m pytest -q tests`

Synthetic fixtures use temporary databases. They never populate the production
paper journal, send a Telegram signal or place an order.
