from datetime import datetime
from types import SimpleNamespace

from market_analyst.quiet_hours import quiet_seconds
from market_analyst.paper_learning import validated_lessons
from market_analyst.agents.core import Candidate


def test_istanbul_quiet_boundaries():
    for stamp, seconds in [
        ('2026-12-04T23:59:59+03:00',0), ('2026-12-05T00:00:00+03:00',50*3600),
        ('2026-12-06T23:59:59+03:00',7201), ('2026-12-07T01:59:59+03:00',1),
        ('2026-12-07T02:00:00+03:00',0), ('2026-12-07T21:00:00+00:00',7200)]:
        assert quiet_seconds(datetime.fromisoformat(stamp)) == seconds


def test_sparse_history_only_proposes():
    c = Candidate('NAS100','BUY',150,149,153,149.99,150)
    rows = [(i,-1,.2,3) for i in range(40)]
    for n in (0,5,39,40):
        result, wait = validated_lessons(c,rows[:n],SimpleNamespace(close=151),SimpleNamespace(high=152))
        lesson = result.strategy_evidence['paper_learning_v1']
        assert wait == (n == 40)
        assert lesson['trade_ids'] == list(range(n))
        assert lesson['missing'] == 40-n
