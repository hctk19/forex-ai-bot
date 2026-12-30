"""Offline importer of PaperSpecV51.csv. No terminal login or network calls."""
import argparse
import csv
import json
import math
from pathlib import Path

ALIASES = {"BRENT":"UKOIL", "WTI":"USOIL", "UK100":"FTSE100", "EU50":"EUSTX50"}


INDEX_CCY = {"GER40":"EUR","FRA40":"EUR","EU50":"EUR","UK100":"GBP","AUS200":"AUD","HK50":"HKD"}


def convert(rows, symbols, *, dynamic_indices=False):
    mapping = {ALIASES.get(s, s.replace("/", "")):s for s in symbols}
    accepted, rejected = {}, {}
    seen = set()
    for row in rows:
        symbol = mapping.get(row.get("symbol"))
        if not symbol:
            continue
        if symbol in seen:
            raise ValueError("Duplicate symbol: "+symbol)
        seen.add(symbol)
        if row.get("connected") != "1" or row.get("accountCcy") != "USD":
            rejected[symbol] = "CONNECTED_USD_DEMO_REQUIRED"
            continue
        try:
            tick, loss, gain, minimum, step, bid, ask = [
                float(row[k]) for k in ("tick","loss","profit","minimum","step","bid","ask")]
            if not all(math.isfinite(v) and v>0 for v in (tick,loss,gain,minimum,step,bid,ask)) or ask<bid:
                raise ValueError
        except (ValueError,TypeError,KeyError):
            rejected[symbol] = "INCOMPLETE_SPEC"
            continue
        # Conversion-dependent values cannot be frozen in a static USD override.
        spec = dict(tick_size=tick, minimum_lot=minimum, lot_step=step,
                    broker_symbol=row["symbol"], reference_mid=(bid+ask)/2, source="IG_MT5_DEMO")
        if row.get("profitCcy") == "USD":
            spec.update(usd_loss_per_tick_one_lot=loss, usd_profit_per_tick_one_lot=gain)
        elif dynamic_indices and symbol in INDEX_CCY and row.get("mode")=="4" and row.get("profitCcy")==INDEX_CCY[symbol]:
            try:
                size=float(row["size"])
                if not math.isfinite(size) or size<=0:
                    raise ValueError
            except (KeyError,TypeError,ValueError):
                rejected[symbol]="INVALID_INDEX_CONTRACT"
                continue
            spec.update(contract_size=size,conversion_ccy=INDEX_CCY[symbol],calc_mode="4")
        elif (row.get("mode") in {"0","5"} and "/" in symbol
              and row.get("profitCcy") == symbol.split("/")[1]):
            try:
                size = float(row["size"])
                if not math.isfinite(size) or size<=0:
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                rejected[symbol] = "INVALID_FX_CONTRACT"
                continue
            spec.update(contract_size=size, conversion_ccy=row["profitCcy"])
        else:
            rejected[symbol] = "DYNAMIC_CONVERSION_REQUIRED"
            continue
        accepted[symbol] = spec
    return accepted, rejected


if __name__ == "__main__":
    from market_analyst.instrument_profiles import INSTRUMENT_PROFILES
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path")
    parser.add_argument("--contracts-only", action="store_true", help="Emit only PAPER_V51_MT5_CONTRACTS JSON")
    parser.add_argument("--dynamic-indices",action="store_true")
    args=parser.parse_args()
    with Path(args.csv_path).open(encoding="utf-8-sig",newline="") as fh:
        valid, invalid = convert(csv.DictReader(fh,delimiter=";"), INSTRUMENT_PROFILES, dynamic_indices=args.dynamic_indices)
    print(json.dumps(valid if args.contracts_only else dict(contracts=valid, review=invalid),allow_nan=False))
