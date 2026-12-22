"""V5.5 paired exit policies and V5.6 forward path diagnostics, in net R units."""
from datetime import datetime, timedelta

STEP = timedelta(minutes=5)
POLICIES = ("half", "breakeven", "lock", "atr", "structure", "stall", "extend")


def initial(opened, trade, vol):
    start = opened.replace(minute=opened.minute//5*5,second=0,microsecond=0)
    risk = abs(trade["entry"]-trade["original_stop"])+trade["friction"]
    sign = 1 if trade["side"]=="BUY" else -1
    target = (sign*(trade["tp1"]-trade["entry"])-trade["friction"])/risk
    return dict(next=start.isoformat(), peak=0., adverse=0., measured=0,
                stop_atr=abs(trade["entry"]-trade["original_stop"])/vol,
                seed=vol/risk, target=target, risk=risk, sign=sign, lows=[], ranges=[], previous=None,
                post=None, arms={name:dict(stop=-1.,target=target) for name in POLICIES})


def _end(arm, reason, value, at):
    arm.update(reason=reason, net_r=value, at=at.isoformat())


def step_arm(name, arm, path, opening, high, low, close, at):
    """A stop changed after the close can only execute from the following bar."""
    stop = arm["stop"]
    stop_hit = low <= stop+1e-10
    target_hit = high >= arm["target"]-1e-10
    partial = name=="half" and not arm.get("half") and arm["target"]>1 and high>=1
    if stop_hit and (target_hit or partial):
        return _end(arm,"UNORDERED",None,at)
    fraction = .5 if arm.get("half") else 1.
    if stop_hit:
        return _end(arm,"STOP",1-fraction + fraction*min(opening,stop),at)
    if target_hit:
        return _end(arm,"TARGET",(1+arm["target"])/2 if partial else 1-fraction + fraction*arm["target"],at)
    if partial:
        arm["half"]=True
    if name=="breakeven" and high>=1:
        arm["stop"]=max(stop,0.)
    elif name=="lock" and high>=1.5:
        arm["stop"]=max(stop,.5)
    elif name=="atr" and path["peak"]>=1:
        width=(sum(path["ranges"])+(14-len(path["ranges"]))*path["seed"])/14
        arm["stop"]=max(stop,close-2*width)
    elif name=="structure" and len(path["lows"])==3:
        left,pivot,right=path["lows"]
        if pivot<min(left,right):
            arm["stop"]=max(stop,pivot)
    elif name=="stall" and path["measured"]==6 and path["peak"]<.25:
        _end(arm,"STALL_6_M5",close,at)
    elif name=="extend" and close>=1:
        arm["target"]=path["target"]+.5


def invalidate(path, reason, now):
    for arm in path["arms"].values():
        if "at" not in arm:
            _end(arm,reason,None,now)
    if path["post"] and not path["post"].get("done"):
        path["post"].update(done=True, outcome="UNKNOWN", at=now.isoformat())
    path["done"]=True
    path["issue"]=reason


def advance(path, trade, opened, source, feed, bars, now):
    if path.get("done"):
        return
    expected=datetime.fromisoformat(path["next"])
    sign, risk=path["sign"],path["risk"]
    def net(price):
        return (sign*(price-trade["entry"])-trade["spread"]/2-trade["friction"])/risk
    for bar in bars[-96:]:
        if bar.timestamp<expected or bar.timestamp+STEP>now:
            continue
        if source!=feed or bar.timestamp!=expected:
            return invalidate(path,"SOURCE_CHANGED" if source!=feed else "GAP",now)
        expected+=STEP
        path["next"]=expected.isoformat()
        high,low=sorted((net(bar.high),net(bar.low)), reverse=True)
        opening,close=net(bar.open),net(bar.close)
        if bar.timestamp<opened:
            if low<=-1+1e-10 or high>=min(1.,path["target"])-1e-10:
                return invalidate(path,"PARTIAL_ENTRY_TOUCH",now)
            continue
        if path["post"] and not path["post"].get("done"):
            post=path["post"]
            post["bars"]+=1
            post["best"]=max(post["best"],high)
            if post["bars"]==6:
                label="RECLAIMED_ENTRY" if post["best"]>=0 else (
                    "CONTINUED_AGAINST" if close < -1 else "NO_RECLAIM")
                post.update(done=True,outcome=label,at=now.isoformat())
        if not path.get("terminal"):
            if low<=-1+1e-10 or high>=path["target"]-1e-10:
                path["terminal"]=bar.timestamp.isoformat()
                if low<=-1+1e-10 and high<path["target"]-1e-10:
                    path["post"]=dict(bars=0,best=-1.)
            else:
                path["pre_peak"]=max(path.get("pre_peak",0.),high)
                path["pre_mae"]=min(path.get("pre_mae",0.),low)
                path["pre_n"]=path.get("pre_n",0)+1
        path["measured"]+=1
        path["peak"]=max(path["peak"],high)
        path["adverse"]=min(path["adverse"],low)
        path["lows"]=(path["lows"]+[low])[-3:]
        last=path["previous"] if path["previous"] is not None else opening
        path["ranges"]=(path["ranges"]+[max(high,last)-min(low,last)])[-14:]
        path["previous"]=close
        for name,arm in path["arms"].items():
            if "at" not in arm:
                step_arm(name,arm,path,opening,high,low,close,now)
        if (path.get("terminal") and all("at" in a for a in path["arms"].values())
                and (not path["post"] or path["post"].get("done"))):
            path["done"]=True
            return


def segment(path):
    if not path.get("pre_n"):
        return "UNMEASURED"
    r=path["pre_peak"]
    return "NO_PROGRESS" if r<.25 else "STALLED" if r<1 else "GAVE_BACK_1R"
