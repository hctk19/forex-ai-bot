"""Forward-only family entry hypotheses and observable paper excursion accounting."""
from dataclasses import replace
from datetime import UTC,datetime,timedelta
import json,sqlite3
import pytest
from market_analyst.agents.core import Candidate
from market_analyst.agents.supervisor import review_candidate
from market_analyst.agents.runtime import PaperJournal
from market_analyst.agents.lab import AgentLab
from market_analyst.agents.family_entry import family_entry
from market_analyst.models import Candle
from market_analyst.telegram_status import status_text

NOW=datetime(2026,11,20,tzinfo=UTC)
def candidate(side='BUY',symbol='EUR/USD'):
    return Candidate(symbol,side,100,99 if side=='BUY' else 101,
        103 if side=='BUY' else 97,99.99,100.01,regime='strong_trend',
        trend='bullish' if side=='BUY' else 'bearish',atr=1,
        news_status='verified_clear',equity=1000,contract_value_per_price_unit=1,
        reference_only=True,quantity_unit='DEMO_PRICE_UNIT')

def evidence(side='BUY'):
    bars=[dict(open=100,high=100.2,low=99.9,close=100.1),
          dict(open=100.1,high=100.8,low=100.05,close=100.7)]
    m15=[dict(close=100),dict(close=100.2)]
    if side=='SELL':
        bars=[dict(open=200-b['open'],high=200-b['low'],low=200-b['high'],close=200-b['close']) for b in bars]
        m15=[dict(close=200-b['close']) for b in m15]
    return {'5m':bars,'15m':m15}

@pytest.mark.parametrize('symbol',['EUR/USD','XAU/USD','BRENT','NAS100'])
@pytest.mark.parametrize('side',['BUY','SELL'])
def test_each_family_has_symmetric_closed_bar_confirmation(symbol,side):
    c=replace(candidate(side,symbol),entry_context=evidence(side))
    result=family_entry(c)
    assert result['accepted'] is True
    assert result['group'] in {'forex','metals','energy','indices'}

def test_metals_reject_extension_forex_tolerates_under_frozen_hypothesis():
    ctx=evidence();ctx['5m'][-1]=dict(open=100.1,high=101.1,low=100.05,close=101)
    assert family_entry(replace(candidate(),entry_context=ctx))['accepted']
    assert not family_entry(replace(candidate(symbol='XAU/USD'),entry_context=ctx))['accepted']

def test_no_entry_evidence_never_qualifies():
    assert not family_entry(candidate())['accepted']

def test_family_lane_is_isolated_and_no_telegram(tmp_path):
    c=replace(candidate(),entry_context=evidence())
    AgentLab(tmp_path/'main.db').consider(c,review_candidate(c),NOW)
    assert not (tmp_path/'main.db').exists()
    with sqlite3.connect(tmp_path/'v3_team_family_confirmation_v1.db') as db:
        assert db.execute('SELECT count(*) FROM v3_paper_trades').fetchone()[0]==1
        assert db.execute('SELECT count(*) FROM v3_paper_notifications').fetchone()[0]==0

@pytest.mark.parametrize('side',['BUY','SELL'])
def test_excursions_survive_restart_and_exclude_ambiguous_exit_bar(tmp_path,side):
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False);c=candidate(side)
    assert j.open(c,review_candidate(c),NOW)
    first=Candle(NOW+timedelta(minutes=5),100,100.8,99.5,100.2)
    j.observe(c.symbol,[first],NOW+timedelta(minutes=10))
    with sqlite3.connect(path) as db:
        before=db.execute('SELECT mfe_r,mae_r,observed_bars,excursion_bars FROM v3_paper_trades').fetchone()
    assert before[0]>0 and before[1]>0 and before[2:]==(1,1)
    j=PaperJournal(path,team_lab=False)
    j.observe(c.symbol,[first],NOW+timedelta(minutes=10))
    terminal=Candle(NOW+timedelta(minutes=10),100,110,90,100)
    j.observe(c.symbol,[terminal],NOW+timedelta(minutes=15))
    with sqlite3.connect(path) as db:
        after=db.execute('SELECT mfe_r,mae_r,observed_bars,excursion_bars,status FROM v3_paper_trades').fetchone()
    assert after[:2]==before[:2]
    assert after[2:]==(2,1,'AMBIGUOUS')
    text=status_text(path,'/hareketler',now=NOW+timedelta(minutes=15))
    assert 'MFE=' in text and 'Cikis mumundaki sira bilinmediginden' in text

def test_first_bar_stop_has_unknown_excursion_not_invented_zero(tmp_path):
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False);c=candidate()
    assert j.open(c,review_candidate(c),NOW)
    j.observe(c.symbol,[Candle(NOW+timedelta(minutes=5),100,100.2,98,98.5)],NOW+timedelta(minutes=10))
    with sqlite3.connect(path) as db:
        row=db.execute('SELECT mfe_r,mae_r,observed_bars,excursion_bars FROM v3_paper_trades').fetchone()
    assert row==(None,None,1,0)
    assert 'bilinmiyor' in status_text(path,'/hareketler',now=NOW+timedelta(minutes=10))

def test_repeat_entry_history_is_evidence_not_a_new_order(tmp_path):
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False);c=candidate()
    assert j.open(c,review_candidate(c),NOW)
    j.observe(c.symbol,[Candle(NOW+timedelta(minutes=5),100,100.2,98,98.5)],NOW+timedelta(minutes=10))
    later=NOW+timedelta(hours=4)
    assert j.open(c,review_candidate(c),later)
    with sqlite3.connect(path) as db:
        review=json.loads(db.execute('SELECT review_json FROM v3_paper_trades ORDER BY id DESC LIMIT 1').fetchone()[0])
    assert review['entry_audit']['previous_same_side'][0]['net_r']<0
