"""Export existing MT5 DEMO fills and fees; never send, modify or cancel an order."""
import argparse,json,os
from datetime import UTC,datetime,timedelta
from pathlib import Path
from market_analyst.execution_costs import build_demo_receipts

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",required=True)
    parser.add_argument("--requests",help="Optional pre-existing order-linked bid/ask JSON list")
    parser.add_argument("--days",type=int,default=30)
    args=parser.parse_args()
    if not 1<=args.days<=365:
        raise SystemExit("days must be 1..365")
    import MetaTrader5 as mt5
    if not mt5.initialize():
        raise SystemExit("Already connected MT5 DEMO terminal unavailable")
    try:
        requests=json.loads(Path(args.requests).read_text(encoding="utf-8")) if args.requests else ()
        now=datetime.now(UTC)
        data=build_demo_receipts(mt5,now-timedelta(days=args.days),now,requests)
        path=Path(args.output).resolve();path.parent.mkdir(parents=True,exist_ok=True)
        temp=path.with_suffix(path.suffix+".tmp")
        temp.write_text(json.dumps(data,allow_nan=False),encoding="utf-8")
        os.replace(temp,path)
        print(f"Exported {len(data['records'])} DEMO fills; no order submitted.")
    finally:
        mt5.shutdown()
if __name__=="__main__":
    main()
