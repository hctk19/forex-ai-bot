"""Convert IG demo bid data to approximate mids with explicit server timezone."""
import argparse
from pathlib import Path
import pandas as pd
from market_analyst.v6_quant import clean


def normalize(path, zone):
    d = pd.read_csv(path,sep=";")
    if d.empty:
        raise ValueError("empty history")
    t = pd.to_datetime(d.pop("server"),format="%Y.%m.%d %H:%M")
    d.index = pd.DatetimeIndex(t).tz_localize(zone,ambiguous="raise",nonexistent="raise").tz_convert("UTC")
    if (d.spread<0).any():
        raise ValueError("negative spread")
    d = d.loc[d.spread>0].copy()
    if d.empty:
        raise ValueError("no observed spreads")
    for k in ("open","high","low","close"):
        d[k] += d.spread/2
    return clean(d)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source",type=Path)
    ap.add_argument("output",type=Path)
    ap.add_argument("--server-zone",required=True)
    args = ap.parse_args()
    files = sorted(args.source.glob("*_*.txt"))
    if not files:
        ap.error("no MT5 exports")
    args.output.mkdir(exist_ok=False)
    for path in files:
        name = path.stem.split("_")[0]
        name = {"UKOIL":"BRENT","USOIL":"WTI","FTSE100":"UK100","EUSTX50":"EU50"}.get(name,name)
        if len(name)==6 and name not in {"NAS100","SPX500","NATGAS","JPN225","AUS200"} and name.isalpha():
            name = name[:3]+"_"+name[3:]
        data = normalize(path,args.server_zone)
        data.to_csv(args.output/(name+".csv"),mode="x",index_label="timestamp",date_format="%Y-%m-%dT%H:%M:%SZ")
        print(name,len(data),data.index.min(),data.index.max())


if __name__=="__main__":
    main()
