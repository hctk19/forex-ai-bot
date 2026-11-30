from datetime import timedelta
import json

from market_analyst import input_replay
from test_primary_history_health_repair import NOW,snapshot


def test_bounded_market_only_capture_can_reconstruct_real_inputs(caplog):
    input_replay._recorded.clear()
    data=snapshot('XAU/USD',broken=None)
    with caplog.at_level('INFO',logger=input_replay.LOG.name):
        input_replay.record(data,NOW)
        input_replay.record(data,NOW+timedelta(minutes=5))
    rows=[json.loads(r.message.split(' | ')[1]) for r in caplog.records]
    assert len(rows)==6
    for tf,series in data.series.items():
        frames=[r for r in rows if r['timeframe']==tf.value]
        rebuilt=[b for r in frames for b in r['rows']]
        assert rebuilt==[[b.timestamp.isoformat(),b.open,b.high,b.low,b.close] for b in series.candles]
        assert frames[0]['provider']=='ig'
        assert all(len(r['rows'])<=50 for r in frames)


def test_fx_is_not_captured_and_new_day_can_capture_again(caplog):
    input_replay._recorded.clear()
    with caplog.at_level('INFO',logger=input_replay.LOG.name):
        input_replay.record(snapshot('EUR/USD',broken=None),NOW)
        assert not caplog.records
        input_replay.record(snapshot('XAG/USD',broken=None),NOW)
        count=len(caplog.records)
        input_replay.record(snapshot('XAG/USD',broken=None),NOW+timedelta(days=1))
    assert len(caplog.records)==count*2
