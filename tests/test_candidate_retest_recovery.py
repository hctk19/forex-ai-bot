from datetime import datetime, timedelta
from types import SimpleNamespace
import sqlite3

from market_analyst.candidate_watch import observe
from market_analyst.instrument_strategies import _chase_retest_checks
from market_analyst.scan_availability import record


def test_watch_keeps_single_and_multiple_blockers_and_resolves_order():
    now=datetime.fromisoformat('2026-12-07T12:05:00+03:00')
    start=now-timedelta(minutes=5)
    attempts=[dict(model='trend_pullback',side='BUY',model_status='ACTIVE',failed=['h1_efficiency']),
              dict(model='break_retest',side='SELL',model_status='ACTIVE',failed=['trigger_structure','candle_body'])]
    evidence=dict(watch_bar=(start.isoformat(),100),watch_provider='ig',profile_fingerprint='p',
                  watch_range=(99.9,100.1),atr=1,attempts=attempts)
    review=dict(symbol='AUD/CAD',blockers=['INSTRUMENT_SETUPS_NOT_CONFIRMED'])
    with sqlite3.connect(':memory:') as db:
        observe(db,review,evidence,now)
        observe(db,review,evidence,now)
        assert db.execute('select count(*) from v3_candidate_checks').fetchone()[0]==2
        observe(db,dict(symbol='AUD/CAD'),{**evidence,'watch_bar':(now.isoformat(),101),
                                        'watch_range':(99.5,101.2)},now+timedelta(minutes=5))
        assert dict(db.execute('select missing,path from v3_candidate_checks'))=={
            'h1_efficiency':'TARGET_FIRST','MULTI:candle_body,trigger_structure':'STOP_FIRST'}


def test_retest_waits_for_touch_and_rejects_failed_hold():
    def bar(c,low,high):
        return SimpleNamespace(open=c,close=c,low=low,high=high)
    before=[bar(100,99.75,100.25) for _ in range(20)]
    broken=bar(103,100,103.3)
    p=SimpleNamespace(maximum_extension_atr=1,maximum_bar_atr=1)
    assert all(_chase_retest_checks(before+[broken,bar(101.2,100.4,101.4)],20,1,100.5,p).values())
    assert not _chase_retest_checks(before+[broken,bar(102,101.5,102.2)],20,1,100.5,p)['fresh_exact_retest']
    assert not _chase_retest_checks(before+[broken,bar(100.3,100,100.6),bar(101,100.4,101.1)],20,1,100.5,p)['fresh_exact_retest']


def test_recovery_counts_observed_open_samples_only(tmp_path):
    path=tmp_path/'availability.db'
    now=datetime.fromisoformat('2026-12-07T12:00:00+03:00')
    for minute,status in [(0,'MISSED'),(5,'MISSED'),(10,'READY'),(15,'CLOSED')]:
        result=record(path,[('AUD/CAD',status)],now+timedelta(minutes=minute))
    a=result['AUD/CAD']
    assert (a['missed'],a['recoveries'],a['last_recovery_seconds'],a['broker_closed'])==(2,1,600,1)
    quiet=datetime.fromisoformat('2026-12-08T01:00:00+03:00')
    assert record(path,[('AUD/CAD','MISSED')],quiet)=={}
