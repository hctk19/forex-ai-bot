"""Read-only demo deal evidence. No orders, account switching or live authority."""
from datetime import UTC,datetime,timedelta
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import sqlite3

SCHEDULE_URL="https://www.ig.com/en/cfd-trading"
SCHEDULE_CHECKED="2026-11-23"
OTC_SYMBOLS=frozenset(("XAU/USD","XAG/USD","WTI","BRENT","NATGAS","GER40","UK100",
    "US30","NAS100","SPX500","JPN225","FRA40","EU50","AUS200","HK50"))

def commission_schedule(raw,symbol):
    known=(raw.get("provider")=="ig_market_batch" and
           raw.get("environment")=="DEMO" and raw.get("account_type")=="CFD" and
           (symbol in OTC_SYMBOLS or (len(symbol)==7 and symbol[3]=="/")))
    if not known:
        return {"commission_status":"UNKNOWN"}
    return dict(commission_status="PUBLIC_OTC_CFD_SCHEDULE_ZERO",
        commission_price_units=0.,commission_source=SCHEDULE_URL,
        commission_schedule_checked=SCHEDULE_CHECKED,
        commission_scope="IG_STANDARD_OTC_CFD_SPREAD_PRICING",
        commission_settlement_verified=False,
        financing_status="NOT_MEASURED",currency_conversion_status="NOT_MEASURED")

def number(value):
    return type(value) in (int,float) and isfinite(value)

def stamp(value):
    if not isinstance(value,str):
        raise ValueError("TIMESTAMP_REQUIRED")
    dt=datetime.fromisoformat(value.replace("Z","+00:00"))
    if dt.utcoffset() is None:
        raise ValueError("AWARE_TIMESTAMP_REQUIRED")
    return dt.astimezone(UTC)

def build_demo_receipts(mt5,start,end,requests=()):
    account=mt5.account_info()
    if account is None or account.trade_mode!=mt5.ACCOUNT_TRADE_MODE_DEMO:
        raise ValueError("CONNECTED_DEMO_ACCOUNT_REQUIRED")
    if not isinstance(account.currency,str) or not account.currency:
        raise ValueError("ACCOUNT_CURRENCY_REQUIRED")
    deals=mt5.history_deals_get(start,end)
    orders=mt5.history_orders_get(start,end)
    if deals is None or orders is None:
        raise ValueError("DEMO_HISTORY_UNAVAILABLE")
    reqs={}
    for r in requests:
        order=r.get("order")
        if type(order) is not int or order in reqs:
            raise ValueError("DUPLICATE_OR_INVALID_REQUEST_ORDER")
        reqs[order]=r
    ordermap={o.ticket:o for o in orders}
    account_ref=sha256((str(account.server)+"|"+str(account.login)).encode()).hexdigest()[:24]
    records=[]
    for d in deals:
        if d.type not in (mt5.DEAL_TYPE_BUY,mt5.DEAL_TYPE_SELL):
            continue
        side="BUY" if d.type==mt5.DEAL_TYPE_BUY else "SELL"
        at=datetime.fromtimestamp(d.time_msc/1000,UTC)
        record=dict(account_ref=account_ref,currency=account.currency,
            deal=int(d.ticket),order=int(d.order),symbol=d.symbol,side=side,
            at=at.isoformat(),price=float(d.price),volume=float(d.volume),
            commission=float(d.commission),fee=float(d.fee),swap=float(d.swap),
            source="MT5_DEMO_HISTORY",slippage_status="REQUEST_QUOTE_MISSING")
        request=reqs.get(d.order)
        order=ordermap.get(d.order)
        if request is not None and order is not None and order.type == (mt5.ORDER_TYPE_BUY if side=="BUY" else mt5.ORDER_TYPE_SELL):
            try:
                qtime=stamp(request["at"])
                setup=datetime.fromtimestamp(order.time_setup_msc/1000,UTC)
                bid,ask=request["bid"],request["ask"]
                valid=(request["symbol"]==d.symbol and request["side"]==side and
                    number(bid) and number(ask) and 0<bid<=ask and
                    0 <= (setup-qtime).total_seconds() <= 2 and
                    0 <= (at-setup).total_seconds() <= 60)
                if valid:
                    record["requested_quote"]=dict(at=qtime.isoformat(),bid=bid,ask=ask,
                        symbol=d.symbol,side=side,order=int(d.order))
                    record["order_setup_at"]=setup.isoformat()
                    record["slippage_price_units"]=(d.price-ask) if side=="BUY" else (bid-d.price)
                    record["slippage_status"]="OBSERVED_REQUEST_TO_FILL_DIFFERENCE"
                else:
                    record["slippage_status"]="REQUEST_QUOTE_NOT_MATCHED"
            except (KeyError,TypeError,ValueError,OverflowError,OSError):
                record["slippage_status"]="REQUEST_QUOTE_INVALID"
        records.append(record)
    return dict(schema_version=1,account_mode="DEMO",source="MT5_DEMO_HISTORY",
        exported_at=end.isoformat(),records=records)

def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS v3_execution_receipts(
        account_ref TEXT NOT NULL,deal INTEGER NOT NULL,payload TEXT NOT NULL,
        PRIMARY KEY(account_ref,deal))""")

def validate_record(r,now):
    if not isinstance(r,dict) or r.get("source")!="MT5_DEMO_HISTORY":
        raise ValueError("INVALID_SOURCE")
    if not isinstance(r.get("account_ref"),str) or not 8<=len(r["account_ref"])<=64:
        raise ValueError("ACCOUNT_REF_REQUIRED")
    if type(r.get("deal")) is not int or r["deal"]<=0 or type(r.get("order")) is not int or r["order"]<=0:
        raise ValueError("INVALID_TICKET")
    if not isinstance(r.get("symbol"),str) or not 1<=len(r["symbol"])<=64 or r.get("side") not in ("BUY","SELL"):
        raise ValueError("INVALID_SYMBOL_SIDE")
    if not isinstance(r.get("currency"),str) or not 3<=len(r["currency"])<=8:
        raise ValueError("INVALID_CURRENCY")
    if not all(number(r.get(k)) for k in ("price","volume","commission","fee","swap")) or r["price"]<=0 or r["volume"]<=0:
        raise ValueError("INVALID_DEAL_NUMBER")
    at=stamp(r.get("at"))
    if at>now+timedelta(seconds=5):
        raise ValueError("FUTURE_FILL")
    clean={k:r[k] for k in ("source","account_ref","deal","order","symbol","side","currency","at",
                            "price","volume","commission","fee","swap")}
    clean["slippage_status"]="REQUEST_QUOTE_MISSING"
    q=r.get("requested_quote")
    if r.get("slippage_status")=="OBSERVED_REQUEST_TO_FILL_DIFFERENCE":
        if not isinstance(q,dict):
            raise ValueError("REQUEST_QUOTE_REQUIRED")
        setup=stamp(r.get("order_setup_at"));qt=stamp(q.get("at"))
        if not (q.get("order")==r["order"] and q.get("symbol")==r["symbol"] and q.get("side")==r["side"] and
                number(q.get("bid")) and number(q.get("ask")) and 0<q["bid"]<=q["ask"] and
                0 <= (setup-qt).total_seconds() <= 2 and 0 <= (at-setup).total_seconds() <= 60):
            raise ValueError("REQUEST_QUOTE_NOT_MATCHED")
        actual=(r["price"]-q["ask"]) if r["side"]=="BUY" else (q["bid"]-r["price"])
        if not number(r.get("slippage_price_units")) or abs(r["slippage_price_units"]-actual)>1e-9:
            raise ValueError("SLIPPAGE_MISMATCH")
        clean.update(requested_quote={k:q[k] for k in ("order","symbol","side","at","bid","ask")},order_setup_at=r["order_setup_at"],
            slippage_price_units=actual,slippage_status="OBSERVED_REQUEST_TO_FILL_DIFFERENCE")
    return clean

def import_receipt_file(db,path,now=None):
    initialize(db)
    path=Path(path)
    if not path.is_file():
        return {"status":"DEMO_RECEIPT_FILE_MISSING","imported":0}
    try:
        if path.stat().st_size>2_000_000:
            raise ValueError("RECEIPT_FILE_TOO_LARGE")
        data=json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data,dict) or data.get("schema_version")!=1 or data.get("account_mode")!="DEMO" or data.get("source")!="MT5_DEMO_HISTORY":
            raise ValueError("DEMO_SOURCE_REQUIRED")
        rows=data["records"]
        if not isinstance(rows,list) or len(rows)>10000:
            raise ValueError("INVALID_RECORD_COUNT")
        now=now or datetime.now(UTC)
        clean=[validate_record(r,now) for r in rows]
        keys=[(r["account_ref"],r["deal"]) for r in clean]
        if len(keys)!=len(set(keys)):
            raise ValueError("DUPLICATE_DEAL")
        imported=0
        # Validate all records before writes; conflicting immutable receipts
        # reject the complete batch instead of silently overwriting evidence.
        with db:
            for r in clean:
                payload=json.dumps(r,sort_keys=True,allow_nan=False)
                old=db.execute("SELECT payload FROM v3_execution_receipts WHERE account_ref=? AND deal=?",
                    (r["account_ref"],r["deal"])).fetchone()
                if old and old[0]!=payload:
                    raise ValueError("RECEIPT_CHANGED")
                if old is None:
                    db.execute("INSERT INTO v3_execution_receipts VALUES(?,?,?)",
                        (r["account_ref"],r["deal"],payload))
                    imported+=1
        return {"status":"IMPORTED","imported":imported}
    except (OSError,KeyError,TypeError,ValueError,OverflowError):
        return {"status":"INVALID_RECEIPT_FILE","imported":0}

def receipt_summary(db):
    try:
        rows=db.execute("SELECT payload FROM v3_execution_receipts").fetchall()
    except sqlite3.OperationalError:
        rows=[]
    groups={}
    for row in rows:
        r=json.loads(row[0])
        key=(r["account_ref"],r["currency"],r["symbol"])
        g=groups.setdefault(key,dict(symbol=r["symbol"],currency=r["currency"],account_ref=r["account_ref"],
            fills=0,commission=0.,fee=0.,swap=0.,slippage_samples=0,slippage_volume=0.,slippage_weighted=0.))
        g["fills"]+=1
        for name in ("commission","fee","swap"):
            g[name]+=r[name]
        if r["slippage_status"]=="OBSERVED_REQUEST_TO_FILL_DIFFERENCE":
            g["slippage_samples"]+=1;g["slippage_volume"]+=r["volume"]
            g["slippage_weighted"]+=r["slippage_price_units"]*r["volume"]
    for g in groups.values():
        g["mean_slippage_price_units"]=g.pop("slippage_weighted")/g["slippage_volume"] if g["slippage_volume"] else None
    return dict(source="IMPORTED_MT5_DEMO_HISTORY",fill_records=len(rows),
                groups=list(groups.values()),paper_history_modified=False,live_orders_allowed=False)

def receipt_report(db):
    report=receipt_summary(db)
    lines=[f"DEMO GERCEKLESME KAYDI: {report['fill_records']} dolum; PAPER islemleriyle birlestirilmez."]
    for g in report["groups"]:
        lines.append(f"{g['symbol']} {g['currency']}: dolum={g['fills']} komisyon={g['commission']} "
            f"ucret={g['fee']} swap={g['swap']} | kayma_ornegi={g['slippage_samples']} "
            f"ortalama_kayma_fiyat_birimi={g['mean_slippage_price_units']}")
    if not report["fill_records"]:
        lines.append("MT5 demo gecmis dosyasi henuz aktarilmadi; gercek kayma olculmus degil.")
    lines.append("Kayma icin ayni emre ait gonderim-oncesi bid/ask gerekir; eksikse sifir kabul edilmez.")
    return lines
