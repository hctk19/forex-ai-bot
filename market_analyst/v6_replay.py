"""Run as python -m market_analyst.v6_replay directory --slip ..."""
import argparse
from collections import Counter
from pathlib import Path
import hashlib
import json
import numpy as np
import pandas as pd
from .v6_quant import clean, panel, group, simulate, EXITS, stats, bootstrap

H = 24


def replay(data, slip, commission):
    fs = panel(data)
    rows, rejected = [], Counter()
    for symbol,f in fs.items():
        d = data[symbol]
        arr = d[["open","high","low","close","spread"]].to_numpy()
        times = d.index
        for rule in f.columns[4:]:
            last = -1
            for i in np.flatnonzero(f.valid & f[rule].ne(0)):
                if i<=last or i+H>=len(f):
                    continue
                # Reserve capacity before looking at future outcomes, even across gaps.
                at = times[i]+pd.Timedelta(minutes=5)
                end = at+pd.Timedelta(minutes=5*H)
                last = times.searchsorted(end)-1
                side,atr = int(f[rule].iat[i]),float(f.atr.iat[i])
                path = arr[i+1:last+1]
                if len(path)!=H:
                    rejected["gap"]+=1
                    results = stressed = dict.fromkeys(EXITS,np.nan)
                else:
                    results = {p:simulate(path,side,atr,p,slip*atr,1,commission*atr) for p in EXITS}
                    stressed = {p:simulate(path,side,atr,p,slip*atr,2,commission*atr) for p in EXITS}
                    if None in results.values() or None in stressed.values():
                        rejected["ambiguous"]+=1
                        results = stressed = dict.fromkeys(EXITS,np.nan)
                for p in EXITS:
                    rows.append((at,end,symbol,group(symbol),rule,f.regime.iat[i],side,p,results[p],stressed[p]))
    return pd.DataFrame(rows,columns="at end symbol family rule regime side policy r stress".split()),dict(rejected)


KEY = ["symbol","rule","regime","policy"]


def rank(train):
    if train.empty:
        return {}
    g = train.groupby(KEY).stress.agg(["mean","std","count"])
    # Conservative simultaneous lower bound, followed by independent holdout.
    penalty = np.sqrt(2*np.log(max(2,len(g))/.05))
    scores = g["mean"]-penalty*g["std"]/np.sqrt(g["count"])
    return scores[(g["count"]>=30)&(scores>0)].to_dict()


def select(test,scores,returns):
    active, taken, veto = [],[],Counter()
    candidates = test.copy()
    candidates["score"] = [scores.get(k,0.) for k in candidates[KEY].itertuples(index=False,name=None)]
    for row in candidates[candidates.score>0].sort_values(["at","score","symbol","rule","policy"],
                                                          ascending=[True,False,True,True,True]).itertuples():
        active = [a for a in active if a.end>row.at]
        if len(active)>=3 or any(a.symbol==row.symbol for a in active):
            veto["capacity"]+=1
            continue
        blocked = False
        for a in active:
            j = returns.index.searchsorted(row.at)
            hist = returns.iloc[max(0,j-96):j][[a.symbol,row.symbol]].dropna()
            corr = hist.corr().iloc[0,1] if len(hist)>=60 else np.nan
            if not np.isfinite(corr) or corr*a.side*row.side>=.70:
                blocked = True
                break
        if blocked:
            veto["correlation_or_missing"]+=1
            continue
        active.append(row)
        taken.append(row.Index)
    return candidates.loc[taken],dict(veto)


def validate(rows,data):
    if rows.empty:
        return {"state":"NO_SAMPLE"}
    start,end = min(d.index.min() for d in data.values()),max(d.index.max() for d in data.values())+pd.Timedelta(minutes=5)
    returns = pd.concat({k:d.close.pct_change() for k,d in data.items()},axis=1).sort_index()
    folds = []
    for left,right in ((.4,.5),(.5,.6),(.6,.7),(.7,.8),(.8,1)):
        cut,until = start+(end-start)*left,start+(end-start)*right
        train = rows[rows.end<cut]
        test = rows[(rows["at"]>=cut)&(rows.end<=until)]
        scores = rank(train)
        picked,veto = select(test,scores,returns)
        veto["unresolved_after_selection"] = int(picked.r.isna().sum())
        picked = picked.dropna(subset=["r","stress"])
        folds.append(dict(start=str(cut),end=str(until),models=len(scores),veto=veto,
                          sample=stats(picked.r),stress=stats(picked.stress)))
    final = folds.pop()
    final["monte_carlo"] = bootstrap(picked.r)
    final["symbols"] = {k:stats(v.r) for k,v in picked.groupby("symbol")}
    final["without_energy"] = stats(picked[~picked.symbol.isin(["WTI","BRENT"])].r)
    final["daily"] = len(picked)/max(1,len(pd.bdate_range(cut,until)))
    q = final["sample"]
    checks = dict(sample=q["n"]>=300,pf=(q["pf"] or 0)>=1.5,mean=(q["mean"] or 0)>.2,
                  drawdown=q["drawdown"]<10,stress=final["stress"]["total"]>0,
                  bootstrap=final["monte_carlo"].get("mean_p05",0)>0,
                  outliers=q["without_best_two"]>0,walk=all(f["stress"]["total"]>0 for f in folds),
                  history=all((d.index[-1]-d.index[0]).days>=1095 for d in data.values()),
                  complete_paths=all(not f["veto"]["unresolved_after_selection"] for f in folds+[final]),
                  independent_broker_fills=False)
    return dict(walk=folds,holdout=final,checks=checks,state="RESEARCH_ONLY",promotion=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("directory",type=Path)
    ap.add_argument("--slip",type=float,required=True,help="one-way slippage / ATR")
    ap.add_argument("--commission",type=float,required=True,help="round trip cost / ATR")
    args = ap.parse_args()
    if not all(np.isfinite(x) and x>=0 for x in (args.slip,args.commission)):
        ap.error("invalid costs")
    data,manifest = {},{}
    for path in sorted(args.directory.glob("*.csv")):
        d = pd.read_csv(path)
        if not d.timestamp.str.endswith("Z").all():
            raise ValueError("UTC Z required")
        d.index = pd.to_datetime(d.pop("timestamp"),utc=True)
        symbol = path.stem.replace("_","/")
        data[symbol] = clean(d)
        manifest[symbol] = dict(rows=len(d),first=str(d.index[0]),last=str(d.index[-1]),
                                sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    if not data:
        ap.error("no normalized M5 files")
    rows,bad = replay(data,args.slip,args.commission)
    report = validate(rows,data)
    report.update(manifest=manifest,excluded=bad,slip=args.slip,commission=args.commission)
    rows.to_csv("v6_paths.csv",index=False)
    rows.groupby(KEY).agg(n=("r","count"),attempts=("r","size"),mean=("r","mean"),stress=("stress","mean")).to_csv("v6_pairs.csv")
    print(json.dumps(report,allow_nan=False,indent=2))


if __name__=="__main__":
    main()
