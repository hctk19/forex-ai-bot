"""Refresh the existing IG batch at the shadow decision boundary."""
from collections import Counter
from datetime import datetime,UTC


def sample(provider,snapshots,feeds,reader,clock=lambda:datetime.now(UTC)):
    ig=getattr(provider,"ig",None) or provider
    cache=getattr(ig,"_paper_quote_cache",None)
    stats=Counter()
    if feeds and callable(getattr(cache,"quote",None)):
        try:
            cache.quote(next(iter(feeds)))
            stats["batch_checked"]=1
        except Exception:
            stats["batch_failed"]=1
    now=clock()
    for symbol,(src,bars,_,news) in feeds.items():
        q={}
        try:
            candidate=reader(provider,snapshots[symbol],now)
            if candidate.get("entry_veto"):
                stats["market_veto"]+=1
                q={"entry_veto":True}
            elif candidate.get("available") and candidate.get("delay_status")=="REALTIME":
                age=(now-datetime.fromisoformat(candidate["quote_at"])).total_seconds()
                if 0<=age<=30 and 0<candidate["bid"]<candidate["ask"]:
                    q=candidate
                    stats["fresh"]+=1
                else:
                    stats["invalid_or_stale"]+=1
            else:
                stats["no_realtime_quote"]+=1
        except (ValueError,TypeError,KeyError,AttributeError,IndexError,ArithmeticError):
            stats["read_error"]+=1
        feeds[symbol]=(src,bars,q,news)
    return now,dict(stats)
