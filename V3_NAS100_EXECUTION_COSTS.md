# NAS100 and execution cost evidence — 2026-11-23

NAS100 CALL -> DEAL around the New York opening is a market-status transition,
not a permanent closed flag. Closed/auction/closings-only remain entry vetoes.
A current observed quote must still match the actual M5 price family; diagnostics
now expose bid/ask, reference provider/close and ratio for rejected prices.
No extra scale factor or filter relaxation is introduced to force a signal.

IG /markets/{epic} v4 uses priceLadder top bid/ask, while older schemas use
snapshot bid/offer. Both are parsed; quote timestamps and dealing status remain
required. All 48 batch quote diagnostics include an explicit NAS100 EPIC/scale.

The IG public standard OTC CFD schedule is spread pricing for Forex, indices
and commodities. Only authenticated DEMO session accountType CFD and the IG
batch quote source can attach PUBLIC_OTC_CFD_SCHEDULE_ZERO.
This is schedule evidence, not settled account-specific charges. Forex DMA,
share CFD, unknown accounts and arbitrary providers do not inherit it.
Financing, conversion, future exit spread and execution slippage stay separate.
Sources checked 2026-11-23:
- https://www.ig.com/en/cfd-trading
- https://www.ig.com/en/forex
- https://www.ig.com/en/charges
- https://labs.ig.com/reference/markets-epic.html

Read existing broker DEMO costs with:
python -m tools.export_mt5_demo_costs --output PRIVATE/mt5_demo_execution_receipts.json

The exporter uses only account_info/history_deals_get/history_orders_get.
It requires an already connected DEMO account; it never calls login/order_send.
Optional --requests PRIVATE/request_quotes.json accepts a pre-existing list of
order-linked bid/ask quotes. Missing request quotes do not become zero slippage.
For each matched market order, symbol, side and order ticket must match; quote
must precede order setup by 0..2 seconds and fill must follow setup by 0..60s.
Signed slippage: BUY fill-ask, SELL bid-fill. Positive = adverse price movement.
It remains a demo execution observation, never guaranteed future live execution.

Copy the private export to the Render persistent disk as
/var/data/mt5_demo_execution_receipts.json using an authenticated operator path.
Never commit private exports to GitHub. No file exists merely because the
importer is installed. V3_EXECUTION_RECEIPTS logs distinguish zero imported
records from observed zero cost. /maliyetler shows imported commission, fee,
swap and matched slippage per account/currency/symbol. Negative amounts are
debits; positive amounts are credits. Different symbols/currencies are not
averaged together. Fills are not independent completed positions.

The importer validates a bounded file atomically and stores immutable,
idempotent records in v3_execution_receipts. These externally supplied records
are audit evidence, not cryptographically verified broker statements.
They never modify PAPER trades, learned parameter authority or risk sizing.
Overall costs_verified remains false without complete execution/funding evidence.
