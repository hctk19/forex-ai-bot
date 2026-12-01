"""Published IG H1 context hours, gated by exact epic and a fresh open status.

IG spot metals: UK CFD product details, note 4 (London 22:00–23:00).
IG energies: ZA CFD product details, London dealing-hours table.
Live 2026-11-30 22:01/22:06 UTC statuses independently confirmed EDITS_ONLY.
No missing active-session hour, holiday or M5/M15 candle is exempted here.
"""
from datetime import UTC,timedelta
from zoneinfo import ZoneInfo

LONDON=ZoneInfo('Europe/London')
NEW_YORK=ZoneInfo('America/New_York')
VERSION='ig_documented_h1_sessions_v1'
EPICS={'XAU/USD':'CS.D.CFDGOLD.BMU.IP','XAG/USD':'CS.D.CFDSILVER.BMU.IP',
       'WTI':'CC.D.CL.BMU.IP','NATGAS':'CC.D.NG.BMU.IP','BRENT':'CC.D.LCO.BMU.IP'}
SOURCES={'metals':'https://www.ig.com/uk/help-and-support/articles/681831-commodities-cfd-product-details',
         'energy':'https://www.ig.com/za/help-and-support/articles/767200-what-are-ig-s-commodities-cfd-product-details'}
_OBSERVED={}


def observe(symbol,epic,status,at):
    if EPICS.get(symbol)==epic:
        _OBSERVED[symbol]=(status,at)


def _open(symbol,at):
    local=at.astimezone(LONDON)
    minute=local.hour*60+local.minute;day=local.weekday()
    if symbol=='BRENT':
        return day<5 and 60<=minute<23*60
    if day==5 or day==6 and minute<23*60 or day==4 and minute>=22*60:
        return False
    return not 22*60<=minute<23*60


def policy(symbol,series,now):
    if not str(getattr(series,'provider','')).lower().startswith('ig'):
        return None
    observed=_OBSERVED.get(symbol)
    if not observed:return None
    status,at=observed
    if status not in {'TRADEABLE','DEAL_NO_EDIT'} or not 0<=(now-at).total_seconds()<=300:
        return None
    # Do not extrapolate the normal London/NY relationship into the US/UK
    # transition weeks, whose exceptional schedules require separate evidence.
    if symbol!='BRENT' and now.astimezone(LONDON).utcoffset()-now.astimezone(NEW_YORK).utcoffset()!=timedelta(hours=5):
        return None
    if not _open(symbol,now):return None
    # Real non-flat H1 evidence in a supposedly closed slot contradicts the
    # default calendar. Preserve the strict validator instead of explaining it away.
    for bar in tuple(getattr(series,'candles',()))[-3:]:
        stamp=bar.timestamp.astimezone(UTC)
        if stamp.minute or stamp.second or stamp.microsecond:return None
        if closed_hour(symbol,bar.timestamp) and bar.high!=bar.low:return None
    source=SOURCES['metals' if symbol.startswith('X') else 'energy']
    return dict(id=VERSION,source=source,epic=EPICS[symbol],checked_at=at.isoformat())


def closed_hour(symbol,start):
    start=start.astimezone(UTC)
    return all(not _open(symbol,start+timedelta(minutes=i)) for i in range(60))


def expected_hour(symbol,now):
    stamp=now.astimezone(UTC).replace(minute=0,second=0,microsecond=0)-timedelta(hours=1)
    for _ in range(72):
        if not closed_hour(symbol,stamp):return stamp
        stamp-=timedelta(hours=1)
    return None


def closed_gap(symbol,before,after):
    before=before.astimezone(UTC);after=after.astimezone(UTC)
    count=int((after-before).total_seconds()/3600)-1
    if count<1 or count>72:return False
    return all(closed_hour(symbol,before+timedelta(hours=i)) for i in range(1,count+1))
