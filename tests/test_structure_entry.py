from datetime import timedelta
from types import SimpleNamespace as NS

from market_analyst.entry_lab import EntryLab
from market_analyst.entry_policies import STRUCTURE_POLICY
from market_analyst.instrument_profiles import get_profile
from market_analyst.instrument_strategies import propose
from market_analyst.models import Timeframe
from market_analyst.structure_entry import PLAYBOOKS, pattern
from test_entry_experiments import change, run_lab
from test_instrument_v1 import NOW, plan_data


def test_families_have_distinct_supported_setup_types():
    for symbol, group in [('EUR/USD','forex'),('XAU/USD','metals'),
                          ('NATGAS','energy'),('NAS100','indices')]:
        p=get_profile(symbol)
        data=plan_data(symbol=symbol)
        histories={tf:series.candles for tf,series in data.series.items()}
        assert p.group==group
        assert pattern(p,histories,1,.6,NOW)['model']==PLAYBOOKS[group] in p.playbooks
    assert len(set(PLAYBOOKS.values()))==4


def test_fx_reclaim_reaches_isolated_paper_with_closed_market_block(tmp_path):
    from test_entry_experiments import provider
    data=change(plan_data(),Timeframe.M5,{-2:dict(close=100.2)})
    trial=propose(data,now=NOW,entry_policy=STRUCTURE_POLICY)
    assert trial['accepted'],trial
    assert trial['evidence']['checks']['ema_reclaim']
    lab=EntryLab(tmp_path/'paper.db')
    run_lab(lab,data)
    assert lab.report(NOW)['lanes'][STRUCTURE_POLICY]['admitted']==1
    closed_dir=tmp_path/'closed'
    closed_dir.mkdir()
    lab=EntryLab(closed_dir/'paper.db')
    run_lab(lab,data,p=provider(data,market=False))
    assert lab.report(NOW)['lanes'][STRUCTURE_POLICY]['admitted']==0
    assert not propose(data,now=NOW+timedelta(minutes=15),entry_policy=STRUCTURE_POLICY)['accepted']


def test_energy_break_retest_requires_a_fresh_touch_and_intact_level(monkeypatch):
    monkeypatch.setattr('market_analyst.family_strategies.trend',lambda bars:1)
    def bar(o,h,l,c,i):
        return NS(open=o,high=h,low=l,close=c,timestamp=NOW+timedelta(minutes=5*i))
    base=[bar(99.9,100,99.8,99.9,i) for i in range(70)]
    broke=bar(99.9,101,99.8,100.8,70)
    hold=bar(100.4,100.7,100.2,100.4,71)
    retest=bar(100.1,100.8,100,100.7,72)
    def checks(m5):
        return pattern(get_profile('NATGAS'),
                       {Timeframe.M5:m5,Timeframe.M15:base,Timeframe.H1:base},1,1,NOW)['checks']
    assert all(checks(base+[broke,hold,retest]).values())
    assert not checks(base+[broke,bar(100.4,100.6,99.8,99.9,71),retest])['hold_level']
    assert not checks(base+[broke,hold,bar(100.5,101,100.4,100.9,72)])['retest']
