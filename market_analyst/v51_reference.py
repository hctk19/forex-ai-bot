"""Supplemental 0.01-lot scenarios. Public references can NEVER mark a fill eligible."""
from datetime import datetime
import math

# IG MetaTrader product sheets 691454, 692056 and 691286.
# Oil is in USD per barrel, metals in USD per ounce. No inference from margin.
UNITS = {"XAU/USD":(100,"USD"), "XAG/USD":(5000,"USD"),
         "WTI":(1000,"USD"), "BRENT":(1000,"USD"),
         "NAS100":(100,"USD"), "SPX500":(250,"USD"), "US30":(10,"USD"),
         "JPN225":(5,"USD"), "EU50":(10,"EUR"), "FRA40":(10,"EUR"),
         "AUS200":(25,"AUD"), "UK100":(10,"GBP"), "HK50":(50,"HKD")}


def capture(db, provider, snapshot, now):
    from .phase3_entry import observed_quote
    remember(db, snapshot.symbol, observed_quote(provider, snapshot, now))


def remember(db, symbol, quote):
    if "USD" not in symbol.split("/") or symbol in UNITS or "/" not in symbol:
        return
    if not quote.get("available") or quote.get("delay_status") != "REALTIME":
        return
    db.execute("""CREATE TABLE IF NOT EXISTS v51_fx (
        symbol TEXT PRIMARY KEY, at TEXT, bid REAL, ask REAL)""")
    db.execute("""INSERT INTO v51_fx VALUES(?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
        at=excluded.at,bid=excluded.bid,ask=excluded.ask WHERE excluded.at>at""",
        (symbol,quote["quote_at"],quote["bid"],quote["ask"]))


def rate(db, ccy, stamp):
    if ccy == "USD":
        return 1., 1., "USD"
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='v51_fx'").fetchone():
        return None
    direct, inverse = ccy+"/USD", "USD/"+ccy
    for name, at, bid, ask in db.execute("SELECT * FROM v51_fx WHERE symbol IN (?,?)", (direct,inverse)):
        if (0 <= (datetime.fromisoformat(stamp)-datetime.fromisoformat(at)).total_seconds() <= 30
                and 0 < bid <= ask and math.isfinite(ask)):
            loss, profit = (ask,bid) if name == direct else (1/bid,1/ask)
            return loss, profit, name+"@"+at
    return None


def supplement(db, trade, risk, stamp):
    if risk["status"] != "UNKNOWN":
        return risk
    symbol = trade.symbol
    contract = UNITS.get(symbol)
    if not contract and "/" in symbol:
        contract = (100000,symbol.split("/")[1])
    if not contract:
        return dict(risk, scenario_reason="NO_REFERENCE_CONTRACT")
    units, currency = contract
    sign = 1 if trade.side == "BUY" else -1
    stop = trade.stop-sign*trade.estimated_slippage
    target = trade.target-sign*trade.estimated_slippage
    if min(stop,target) <= 0 or sign*(target-trade.entry) <= 0:
        return risk
    local_loss = .01*units*abs(trade.entry-stop)
    local_gain = .01*units*abs(target-trade.entry)
    scenario = dict(source="IG_PUBLIC_SCENARIO", account_verified=False, currency=currency,
                    stop_local=local_loss, target_local=local_gain, units_per_lot=units)
    conversion = ((1/stop,1/target,"EXIT_LEVEL") if symbol.startswith("USD/")
                  else rate(db,currency,stamp))
    if conversion:
        loss, gain, source = conversion
        scenario.update(stop_usd=local_loss*loss, target_usd=local_gain*gain, fx=source)
    else:
        scenario.update(reason="FRESH_CONVERSION_REQUIRED")
    return dict(risk, scenario=scenario)
