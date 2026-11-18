"""An absent, malformed or failed role must never approve a paper entry."""
import pytest
from market_analyst.agents import supervisor as s
from market_analyst.agents.core import Candidate, Finding

ROLES = [(s.market_scanner,'market_scanner'),(s.strategy_agent,'strategy'),
         (s.macro_news_agent,'macro_news'),(s.execution_agent,'execution'),
         (s.risk_manager,'risk_manager'),(s.trade_manager,'trade_manager'),
         (s.performance_agent,'performance')]

@pytest.mark.parametrize('module,role',ROLES)
@pytest.mark.parametrize('failure',['none','identity','boolean','metrics','runtime'])
def test_invalid_role_report_blocks_and_preserves_team(monkeypatch,module,role,failure):
    for agent,name in ROLES:
        monkeypatch.setattr(agent,'evaluate',lambda c,n=name: Finding(n,True,'OK'))
    bad = {'none':None,'identity':Finding('impostor',True,'OK'),
           'boolean':Finding(role,'false','OK'),'metrics':Finding(role,True,'OK',None)}
    def evaluate(c):
        if failure=='runtime':
            raise RuntimeError('isolated provider failure')
        return bad[failure]
    monkeypatch.setattr(module,'evaluate',evaluate)
    c=Candidate(symbol='EUR/USD',side='BUY',entry=100,stop=99,target=103,bid=100,ask=100)
    result=s.review_candidate(c)
    assert result['decision']=='WAIT'
    assert not result['live_trading_allowed']
    assert len(result['findings'])==7
    assert len(set(f['agent'] for f in result['findings']))==7
    report=next(f for f in result['findings'] if f['agent']==role)
    assert report['passed'] is False
    assert report['reason'] in {'INVALID_AGENT_REPORT','AGENT_EVALUATION_FAILED'}
    messages=result['collaboration']['rounds'][1]['messages']
    assert any(m['sender']==role and m['action']=='VETO_PAPER_ENTRY' for m in messages)
    assert messages[-1]['action']=='WAIT'

def test_process_shutdown_is_not_swallowed(monkeypatch):
    def stop(c): raise KeyboardInterrupt()
    monkeypatch.setattr(s.market_scanner,'evaluate',stop)
    with pytest.raises(KeyboardInterrupt):
        s.review_candidate(Candidate('EUR/USD','BUY',100,99,103,100,100))
