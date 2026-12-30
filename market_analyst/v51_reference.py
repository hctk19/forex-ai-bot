"""Supplemental 0.01-lot scenarios. Public references can NEVER mark a fill eligible."""
from datetime import datetime, UTC, timedelta
import math
import json
import os
from . import v51_risk

# IG MetaTrader product sheets 691454, 692056 and 691286.
# Oil is in USD per barrel, metals in USD per ounce. No inference from margin.
UNITS = {"XAU/USD":(100,"USD"), "XAG/USD":(5000,"USD"),
         "WTI":(1000,"USD"), "BRENT":(1000,"USD"),
         "NAS100":(100,"USD"), "SPX500":(250,"USD"), "US30":(10,"USD"),
         "JPN225":(5,"USD"), "EU50":(10,"EUR"), "FRA40":(10,"EUR"),
         "AUS200":(25,"AUD"), "UK100":(10,"GBP"), "HK50":(50,"HKD")}


INDEX_CCY = {"GER40":"EUR","FRA40":"EUR","EU50":"EUR","UK100":"GBP","AUS200":"AUD","HK50":"HKD"}


def capture(db, provider, snapshot, now):
    from .phase3_entry import observed_quote
    remember(db, snapshot.symbol, observed_quote(provider, snapshot, now))


def _quote_at(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("naive quote time")
    return stamp.astimezone(UTC)


def remember(db, symbol, quote):
    if "USD" not in symbol.split("/") or symbol in UNITS or "/" not in symbol:
        return
    if not quote.get("available") or quote.get("delay_status") != "REALTIME":
        return
    try:
        stamp = _quote_at(quote["quote_at"])
        bid, ask = quote["bid"], quote["ask"]
        if not all(type(v) in (int,float) and math.isfinite(v) and v>0 for v in (bid,ask)) or bid>ask:
            return
    except (KeyError,TypeError,ValueError):
        return
    at=stamp.isoformat()
    db.execute("""CREATE TABLE IF NOT EXISTS v51_fx (
        symbol TEXT PRIMARY KEY, at TEXT, bid REAL, ask REAL)""")
    db.execute("""INSERT INTO v51_fx VALUES(?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
        at=excluded.at,bid=excluded.bid,ask=excluded.ask WHERE excluded.at>at""",
        (symbol,at,bid,ask))
    # Keep a small as-of history so a newer quote cannot erase the conversion
    # available at the candidate's earlier decision timestamp.
    db.execute("""CREATE TABLE IF NOT EXISTS v6_fx_quotes(
        symbol TEXT, at TEXT, bid REAL, ask REAL, PRIMARY KEY(symbol,at))""")
    db.execute("INSERT OR IGNORE INTO v6_fx_quotes VALUES(?,?,?,?)",(symbol,at,bid,ask))
    db.execute("DELETE FROM v6_fx_quotes WHERE symbol=? AND at<?",
               (symbol,(stamp-timedelta(minutes=5)).isoformat()))


def rate(db, ccy, stamp):
    if ccy == "USD":
        return 1., 1., "USD"
    try:
        cutoff = _quote_at(stamp)
    except (ValueError,TypeError):
        return None
    direct, inverse = ccy+"/USD", "USD/"+ccy
    eligible=[]
    for table in ("v6_fx_quotes","v51_fx"):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            continue
        for name, at, bid, ask in db.execute(f"SELECT * FROM {table} WHERE symbol IN (?,?)", (direct,inverse)):
            try:
                dt=_quote_at(at)
                if (0 <= (cutoff-dt).total_seconds() <= 30 and 0 < bid <= ask
                        and math.isfinite(bid) and math.isfinite(ask)):
                    loss, profit = (ask,bid) if name == direct else (1/bid,1/ask)
                    eligible.append((dt,name,loss,profit))
            except (ValueError,TypeError,ArithmeticError):
                continue
    if eligible:
        dt,name,loss,profit=max(eligible,key=lambda row:(row[0],row[1]))
        return loss,profit,name+"@"+dt.isoformat()
    return None


def coverage():
    """Report configuration presence/shape, not verified broker execution."""
    from .instrument_profiles import INSTRUMENT_PROFILES
    def document(key):
        try:
            value=json.loads(os.getenv(key,"{}"))
            return value if isinstance(value,dict) else {}
        except (TypeError,ValueError):
            return {}
    static=document(v51_risk.SPEC_KEY)
    mt5=document("PAPER_V51_MT5_CONTRACTS")
    configured, missing, invalid = [], [], []
    for symbol in sorted(INSTRUMENT_PROFILES):
        if symbol in static:
            spec=static[symbol]
            fields=v51_risk.FIELDS
        elif symbol in mt5:
            spec=mt5[symbol]
            fields=("tick_size","minimum_lot","lot_step","reference_mid")
            if isinstance(spec,dict) and spec.get("source")=="IG_MT5_DEMO":
                fields+=("contract_size",) if spec.get("conversion_ccy") else ("usd_loss_per_tick_one_lot","usd_profit_per_tick_one_lot")
            else:
                invalid.append(symbol);continue
        else:
            missing.append(symbol);continue
        if not isinstance(spec,dict) or not all(type(spec.get(k)) in (int,float) and math.isfinite(spec[k]) and spec[k]>0 for k in fields):
            invalid.append(symbol)
        else:
            configured.append(symbol)
    return dict(total=len(INSTRUMENT_PROFILES),configured_shape_only=configured,missing=missing,invalid=invalid,
                broker_verified=False,live_allowed=False)


def supplement(db, trade, risk, stamp):
    if risk.get("reason") != "MISSING_USD_TICK_SPEC":
        return risk
    verified = configured(db, trade, stamp)
    if verified is not None:
        return verified
    risk = dict(risk, contract_diagnostic=contract_diagnostic(db, trade, stamp))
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


def configured(db, trade, stamp):
    """Separate V5-only config. Never feed experimental contract data to the main bot."""
    try:
        spec = json.loads(os.getenv("PAPER_V51_MT5_CONTRACTS","{}")).get(trade.symbol)
        if not spec or spec.get("source") != "IG_MT5_DEMO":
            return None
        if not .8 <= trade.entry/spec["reference_mid"] <= 1.2:
            return None
        ccy = spec.get("conversion_ccy")
        if ccy:
            if trade.symbol in INDEX_CCY:
                if INDEX_CCY[trade.symbol] != ccy or spec.get("calc_mode") != "4":
                    return None
            elif not trade.symbol.endswith("/"+ccy):
                return None
            if trade.symbol.startswith("USD/"):
                d = 1 if trade.side == "BUY" else -1
                fx = (1/(trade.stop-d*trade.estimated_slippage),
                      1/(trade.target-d*trade.estimated_slippage),"EXIT_LEVEL")
            else:
                fx = rate(db,ccy,stamp)
            if not fx:
                return None
            local = spec["contract_size"]*spec["tick_size"]
            spec.update(usd_loss_per_tick_one_lot=local*fx[0],usd_profit_per_tick_one_lot=local*fx[1])
        result = v51_risk.assess(trade.symbol,trade.side,trade.entry,trade.stop,trade.target,
                                 trade.estimated_slippage,trade.equity,override=spec)
        return dict(result,source=spec["source"],fx=fx[2] if ccy else "USD")
    except (TypeError,ValueError,AttributeError,KeyError,ArithmeticError):
        return None


def contract_diagnostic(db, trade, stamp):
    try:
        specs=json.loads(os.getenv("PAPER_V51_MT5_CONTRACTS","{}"))
        if not isinstance(specs,dict):
            return "INVALID_MT5_CONTRACT_DOCUMENT"
        spec=specs.get(trade.symbol)
        if spec is None:
            return "MT5_CONTRACT_MISSING"
        if not isinstance(spec,dict) or spec.get("source")!="IG_MT5_DEMO":
            return "MT5_CONTRACT_SOURCE_INVALID"
        if not .8 <= trade.entry/spec["reference_mid"] <= 1.2:
            return "MT5_PRICE_FAMILY_MISMATCH"
        ccy=spec.get("conversion_ccy")
        if ccy and not trade.symbol.startswith("USD/") and not rate(db,ccy,stamp):
            return "FRESH_CONVERSION_REQUIRED"
        return "MT5_CONTRACT_INCOMPLETE_OR_INVALID"
    except (TypeError,ValueError,KeyError,ArithmeticError):
        return "MT5_CONTRACT_INCOMPLETE_OR_INVALID"
