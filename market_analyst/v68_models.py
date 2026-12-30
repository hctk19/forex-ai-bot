"""Research only. Fixed, causal hourly hypotheses; no production orders."""
import numpy as np
import pandas as pd


def signals(d, hours):
    if hours not in (1,4):
        raise ValueError("H1 or H4 required")
    price=d.close
    prior=price.shift()
    tr=pd.concat([d.high-d.low,(d.high-prior).abs(),(d.low-prior).abs()],axis=1).max(axis=1)
    atr=tr.rolling(14).mean()
    high=d.high.shift().rolling(20).max()
    low=d.low.shift().rolling(20).min()
    slow=price.rolling(40).mean()
    fast=price.rolling(10).mean()
    up=(fast>slow)&(slow>slow.shift(4))
    down=(fast<slow)&(slow<slow.shift(4))
    def side(a,b):
        return a.astype(int)-b.astype(int)
    if hours==1:
        rules=dict(
            h1_reclaim=side(up&(prior<=fast.shift())&(price>fast),
                            down&(prior>=fast.shift())&(price<fast)),
            h1_squeeze=side((price>high)&(atr.shift()<atr.shift().rolling(20).median()),
                            (price<low)&(atr.shift()<atr.shift().rolling(20).median())),
            h1_rejection=side((d.low<low)&(price>low)&(price>d.open),
                              (d.high>high)&(price<high)&(price<d.open)))
    else:
        z=(price-slow)/atr
        rules=dict(
            h4_channel=side(up&(price>high),down&(price<low)),
            h4_reversion=side((z.shift()<-2)&(z>=-2),(z.shift()>2)&(z<=2)),
            h4_momentum=side(up&(price.diff(3)>2*atr)&(price.shift().diff(3)<=2*atr.shift()),
                             down&(price.diff(3)<-2*atr)&(price.shift().diff(3)>=-2*atr.shift())))
    f=pd.DataFrame(rules,index=d.index)
    # Complete OHLC bars only. Do not interpolate closed sessions or holes.
    # Flag irregular lookbacks separately; never treat them as qualified evidence.
    dt=d.index.to_series().diff()
    f['regular']=dt.eq(pd.Timedelta(hours=hours)).rolling(43).sum().eq(43)
    ok=(atr>0)&(price.pct_change().abs().rolling(43).max()<.15)&(dt.rolling(43).count()==43)
    ok &= (dt>pd.Timedelta(hours=80)).rolling(43).sum().eq(0)
    f['atr']=atr.where(ok)
    return f


def cost_band(spread,atr):
    if not np.isfinite([spread,atr]).all() or min(spread,atr)<=0:
        return "INVALID"
    ratio=spread/atr
    return "LOW" if ratio<=.075 else "MEDIUM" if ratio<=.15 else "HIGH"
