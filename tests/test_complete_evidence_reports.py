"""Complete evidence reports do not invent history or change trading authority."""
from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace as NS
import pytest
from market_analyst.evidence_reports import blocker_summary,team_report,experiment_report,nonfx_veto_report
from market_analyst.telegram_status import status_text,authorized_command
from market_analyst.agents.runtime import PaperJournal
from market_analyst.agents.lab import AgentLab
from market_analyst.assets import get_asset_profile
from market_analyst.market_groups import coverage_payload
from market_analyst.models import Decision,Candle
from market_analyst.agents.core import Candidate
from market_analyst.agents.supervisor import review_candidate

NOW=datetime(2026,11,20,tzinfo=UTC)

def test_legacy_ai_prose_removed_without_losing_veto_codes():
    raw='UNRESOLVED_CONTEXT_RISK, TARGET_MICRO_ZONE_BYPASS: plan zorunlu AI incelemesi gerektiriyor., REGIME_NOT_STRICT: eski AI aciklamasi'
    out=blocker_summary(raw)
    assert out=='UNRESOLVED_CONTEXT_RISK, TARGET_MICRO_ZONE_BYPASS, REGIME_NOT_STRICT'
    assert 'AI' not in out

def test_session_has_own_timestamp_symbol_action_and_sample():
    review=dict(decision='WAIT',collaboration={'rounds':[{'messages':[
        dict(sender='performance',recipient='strategy',issue='NEGATIVE_MATCHED_COHORT',
             action={'sample':12,'mean_r':-.4,'instruction':'TEST_FILTER_IN_SEPARATE_PAPER_LAB'})]}]},
        findings=[dict(agent='performance',metrics={'sample':12})])
    out='\n'.join(team_report(dict(at='2026-11-19T12:00:00+00:00',symbol='HK50',review_json=json.dumps(review))))
    for text in ('2026-11-19T12:00:00','HK50','Eylem','sample','12','-0.4'):
        assert text in out

def test_missing_session_is_not_invented():
    assert 'Kayitli ajan gorusmesi yok' in '\n'.join(team_report(None))

def test_nonfx_veto_uses_latest_directional_record_and_keeps_rr_evidence():
    def row(at,rr):
        return dict(at=at,payload=json.dumps({'assets':{'XAU/USD':dict(decision='BUY',
            confidence=72,final_decision='WAIT',blockers=['GROUP_NET_RR_THRESHOLD'],
            group_policy={'net_rr':rr,'minimum_rr':1.7},agent_findings=[])}}))
    out='\n'.join(nonfx_veto_report([row('new',1.4),row('old',1.2)]))
    assert out.count('XAU/USD BUY')==1
    assert 'Net RR=1.4' in out and 'gereken=1.7' in out

def test_final_findings_are_persisted_in_scan_payload():
    profile=get_asset_profile('XAU/USD')
    result=dict(decision='WAIT',findings=[dict(agent='execution',passed=False,reason='ENTRY_TOO_FAR')],
                group_policy={'net_rr':1.4,'minimum_rr':1.7})
    item=dict(profile=profile,analysis=NS(decision=Decision.BUY,confidence=72),
              snapshot=None,v3_group_result=result)
    record=coverage_payload([profile],[item],{},NOW)['assets']['XAU/USD']
    assert record['final_decision']=='WAIT'
    assert record['agent_findings'][0]['reason']=='ENTRY_TOO_FAR'
    assert record['group_policy']['net_rr']==1.4

@pytest.mark.parametrize('command',['/adaylar','/kayiplar','/deneyler','/ajanlar'])
def test_new_commands_authorized_and_read_only(tmp_path,command):
    path=tmp_path/'main.db';PaperJournal(path,team_lab=False)
    before=path.read_bytes();files=set(tmp_path.iterdir())
    msg={'message':{'chat':{'id':123},'text':command,'date':NOW.timestamp()}}
    assert authorized_command(msg,123,NOW.timestamp())==command
    assert authorized_command(msg,456,NOW.timestamp()) is None
    out=status_text(path,command,now=NOW)
    assert 'PAPER / DEMO' in out and 'okunamiyor' not in out
    assert path.read_bytes()==before
    assert set(tmp_path.iterdir())==files

def test_empty_experiments_explicitly_require_validation_and_no_promotion(tmp_path):
    out='\n'.join(experiment_report(AgentLab(tmp_path/'main.db').report()))
    assert 'en az 40' in out and 'Otomatik terfi YOK' in out
    assert 'kapanan=0' in out
    assert not list(tmp_path.iterdir())

def test_loss_entry_and_exit_evidence_and_notebook(tmp_path):
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False)
    c=Candidate(symbol='EURUSD',side='BUY',entry=1.1,stop=1.095,target=1.111,
        bid=1.0999,ask=1.1001,regime='strong_trend',trend='bullish',
        news_status='verified_clear',equity=1000,contract_value_per_price_unit=100000,atr=.002)
    review=review_candidate(c)
    review['entry_audit']={'confidence':74,'atr':.002,'trend':'bullish','assumed_costs':True}
    assert j.open(c,review,NOW)
    j.observe('EURUSD',(Candle(NOW+timedelta(minutes=5),1.1,1.1002,1.094,1.0945),),NOW+timedelta(minutes=10))
    report=status_text(path,'/kayiplar',now=NOW+timedelta(minutes=10))
    assert 'confidence' in report and '74' in report and 'exit=SL' in report
    notebook=j.export_notebook(now=NOW).read_text(encoding='utf-8-sig')
    assert 'Giris kaniti:' in notebook and 'confidence' in notebook
