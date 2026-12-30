"""Bounded market-only input evidence for reproducing real planner rejections."""
import json
import logging

from .market_groups import group_for
from .models import Timeframe

LOG=logging.getLogger(__name__)
_recorded={}


def record(snapshot,now):
    symbol=getattr(snapshot,'symbol',None)
    if group_for(symbol) not in {'forex','metals','energy','indices'}:
        return
    day=now.date().isoformat()
    if _recorded.get(symbol)==day:
        return
    capture=symbol+'@'+now.isoformat()
    captured=False
    for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1):
        series=getattr(snapshot,'series',{}).get(tf)
        if series is None:
            continue
        rows=[[b.timestamp.isoformat(),b.open,b.high,b.low,b.close]
              for b in series.candles[-260:]]
        parts=[rows[i:i+50] for i in range(0,len(rows),50)]
        for i,part in enumerate(parts):
            try:
                message=json.dumps(dict(capture=capture,symbol=symbol,at=now.isoformat(),
                    timeframe=tf.value,provider=str(series.provider),part=i,total_parts=len(parts),
                    rows=part),allow_nan=False,separators=(',',':'))
            except (ValueError,TypeError):
                LOG.warning('V3_INPUT_REPLAY_INVALID | symbol=%s | timeframe=%s',symbol,tf.value)
                break
            LOG.info('V3_INPUT_REPLAY | %s',message)
            captured=True
    if captured:
        _recorded[symbol]=day
