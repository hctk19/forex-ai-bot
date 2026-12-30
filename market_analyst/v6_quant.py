"""V6.6 experimental research only. No broker client or production writes."""
from collections import Counter
from datetime import datetime, UTC
import json
import math
from pathlib import Path
import sqlite3
import numpy as np
import pandas as pd

EXITS = ("fixed", "partial", "breakeven", "trail", "stalled", "dynamic")
SPECIAL = {"WTI","BRENT","NATGAS","XAU/USD","XAG/USD","NAS100"}


def group(symbol):
    return symbol if symbol in SPECIAL else ("fx" if "/" in symbol else "index")


def clean(df):
    d = df.copy()
    d.index = pd.DatetimeIndex(d.index)
    if d.index.tz is None or not d.index.is_monotonic_increasing or not d.index.is_unique:
        raise ValueError("timestamps must be ordered, unique and timezone aware")
    d.index = d.index.tz_convert("UTC")
    if (d.index != d.index.floor("5min")).any():
        raise ValueError("off-grid")
    o,h,l,c,s = (d[x].astype(float) for x in ("open","high","low","close","spread"))
    if (not np.isfinite(np.array([o,h,l,c,s])).all() or
            ((l<=0)|(l>np.minimum(o,c))|(h<np.maximum(o,c))|(s<=0)|(s>=l*.05)).any()):
        raise ValueError("invalid price or spread")
    return d.astype(float)


def features(d):
    o,h,l,c = (d[k] for k in ("open","high","low","close"))
    a = pd.concat([h-l,(h-c.shift()).abs(),(l-c.shift()).abs()],axis=1).max(axis=1).rolling(14).mean()
    m = c.rolling(20).mean()
    top,bot = h.shift().rolling(20).max(),l.shift().rolling(20).min()
    trend = (m-c.rolling(48).mean())/a
    z = (c-m)/a
    vol = a/a.rolling(48).mean()
    regime = np.select([vol>1.5,(c>top)|(c<bot),trend.abs()>1],
                       ["volatile","breakout","trend"],default="range")
    f = pd.DataFrame(dict(atr=a,regime=regime,ret=c.pct_change(12)),index=c.index)
    valid = ((c.index-c.index.to_series().shift(63))==pd.Timedelta(minutes=315)) & (a>0)
    f["valid"] = valid & (c.pct_change().abs().rolling(63).max()<.15)
    def side(buy,sell):
        return buy.astype(int)-sell.astype(int)
    f["trend"] = side((trend>1)&(z>0)&(z.shift()<=0),(trend< -1)&(z<0)&(z.shift()>=0))
    f["pullback"] = side((trend>1)&(l<m)&(c>m)&(c>o),(trend< -1)&(h>m)&(c<m)&(c<o))
    f["reversion"] = side((regime=="range")&(z< -1.5)&(c>o),(regime=="range")&(z>1.5)&(c<o))
    f["retest"] = side((c.shift()>top.shift())&(l<=top.shift())&(c>top.shift()),
                       (c.shift()<bot.shift())&(h>=bot.shift())&(c<bot.shift()))
    f["momentum"] = side(c.diff(3)>2*a,c.diff(3)<-2*a)
    f["expansion"] = side((vol>1.3)&(c>top),(vol>1.3)&(c<bot))
    f["session"] = f.momentum * c.index.hour.isin([7,8,13,14])
    f["sweep"] = side((l<bot)&(c>bot)&(c>o),(h>top)&(c<top)&(c<o))
    return f


def panel(data):
    fs = {k:features(v) for k,v in data.items()}
    for family in set(map(group,fs)):
        keys = [k for k in fs if group(k)==family]
        r = pd.concat({k:fs[k].ret.where(fs[k].valid) for k in keys},axis=1)
        ranks = r.rank(axis=1,pct=True).where(r.count(axis=1)>=3)
        for k in keys:
            x = ranks[k].reindex(fs[k].index)
            fs[k]["relative"] = (x>.8).astype(int)-(x<=.34).astype(int)
    return fs


def simulate(path,side,atr,policy,slip=0.,stress=1.,fee=0.):
    # Mid OHLC. Stops use adverse gap fills. Updates only affect subsequent bars.
    risk = atr*(2 if policy=="dynamic" else 1.5)
    entry = path[0][0]+side*(stress*path[0][4]/2+slip*stress)
    stop, target, size, bank, best = -1., 2., 1., 0., 0.
    for i,(o,h,l,c,s) in enumerate(path):
        def mark(x):
            return ((x-entry)*side-stress*(s/2+slip))/risk
        hi,lo = sorted([mark(h),mark(l)],reverse=True)
        if lo<=stop:
            if hi>=target and mark(o)>stop:
                return None
            return bank+size*min(stop,mark(o))-fee/risk
        if hi>=target:
            return bank+size*target-fee/risk
        best = max(best,hi)
        if policy=="partial" and size==1 and hi>=1:
            size,bank = .5,.5
        if policy=="breakeven" and best>=1:
            stop = 0.
        if policy in ("trail","dynamic"):
            stop = max(stop,mark(c)-(.8 if policy=="trail" else 1.2))
        if policy=="stalled" and i>=5 and best<.3:
            stop = max(stop,-.5)
    return bank+size*mark(c)-fee/risk


def stats(values):
    x = np.asarray(values,float)
    line = np.r_[0,x.cumsum()]
    loss = -x[x<0].sum()
    return dict(n=len(x),total=float(x.sum()),mean=float(x.mean()) if len(x) else None,
                wins=int((x>0).sum()),pf=float(x[x>0].sum()/loss) if loss else None,
                drawdown=float((np.maximum.accumulate(line)-line).max()),
                without_best_two=float(np.sort(x)[:-2].sum()))


def bootstrap(values, trials=2000):
    x = np.asarray(values,float)
    if len(x)<20:
        return {}
    rng = np.random.default_rng(66)
    b = max(3,round(len(x)**(1/3)))
    means,dd = [],[]
    for _ in range(trials):
        idx = rng.integers(len(x),size=(math.ceil(len(x)/b),1))
        y = x[((idx+np.arange(b))%len(x)).ravel()[:len(x)]]
        means.append(y.mean())
        dd.append(stats(y)["drawdown"])
    return dict(mean_p05=float(np.quantile(means,.05)),dd_p95=float(np.quantile(dd,.95)),
                loss_probability=float(np.mean(np.array(means)<=0)))
