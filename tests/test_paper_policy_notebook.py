"""Paper policy consistency and persisted agent deliberation."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import pytest
from market_analyst import trade_plan as tp, provider_router as router
from market_analyst.models import Timeframe
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.agents.runtime import PaperJournal

@pytest.mark.parametrize('symbol,floor',[('GBP/USD',1.5),('XAU/USD',1.5),('BRENT',1.5)])
def test_paper_planner_never_uses_legacy_ai_rr_discount(monkeypatch,symbol,floor):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    _,v=tp.build_trade_plan(direction=TrendDirection.BULLISH,reference_price=100,
        reference_price_source='test',entry_zones=[],target_zones=[],setup_atr=1,
        minimum_rr=1.5,audit_symbol=symbol,scalp_target_mode=True)
    from market_analyst.market_groups import group_policy
    assert v.minimum_rr==max(1.5,group_policy(symbol)['minimum_rr'])

@pytest.mark.parametrize('lag,valid',[(0,True),(300,False),(600,False)])
def test_paper_router_requires_latest_completed_m5(monkeypatch,lag,valid):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    now=datetime(2026,11,19,0,28,tzinfo=UTC);expected=now.replace(minute=20)
    monkeypatch.setattr(router,'_expected_latest_completed_candle',lambda *a:expected)
    monkeypatch.setattr(router,'_yahoo_market_is_open',lambda *a:True)
    provider=object.__new__(router.HybridMarketDataProvider)
    ok,reason,_=provider._commodity_freshness('WTI',Timeframe.M5,
        expected-timedelta(seconds=lag),3600,now,
        evaluator=lambda *a,**k:SimpleNamespace(reason='BASELINE'))
    assert ok is valid
    if not valid: assert reason=='EXPECTED_COMPLETED_CANDLE_MISSING'

def test_agent_conversation_is_exported_after_journal_restart(tmp_path):
    now=datetime(2026,11,19,tzinfo=UTC)
    path=tmp_path/'paper.db';j=PaperJournal(path)
    j.record_review(dict(symbol='BRENT',decision='WAIT',blockers=['STALE_QUOTE'],
        collaboration={'rounds':[{'messages':[dict(sender='market_scanner',
        recipient='strategy',issue='STALE_QUOTE',action='WAIT_FOR_CURRENT_DATA')]}]}),now)
    text=PaperJournal(path).export_notebook(now=now).read_text(encoding='utf-8-sig')
    assert 'AJAN KARAR VE GELISTIRME DEFTERI' in text
    assert 'WAIT_FOR_CURRENT_DATA' in text and 'market_scanner' in text
    assert 'AJAN DENEY RAPORU' in text
