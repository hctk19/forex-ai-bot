"""Warm independent PRICE aggregation and fail-closed delay diagnostics."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import pytest
from market_analyst.ig_streaming import IGStreamingManager, _delay_status, _delayed_price

class Store:
    def __init__(self): self.writes=[]
    def upsert(self,symbol,tf,candles,**kw): self.writes.extend(candles)
    def completed_candles(self,*a,**k): return ()

def setup():
    store=Store();manager=IGStreamingManager(SimpleNamespace(),store)
    manager._epic_to_symbol={'test':'XAU/USD'}
    return manager,store

def tick(manager,at,mid=100,delay='0'):
    manager.handle_price_update('test',dict(TIMESTAMP=str(int(at.timestamp()*1000)),
        BIDPRICE1=str(mid-.1),ASKPRICE1=str(mid+.1),DLG_FLAG='DEAL',DELAY=delay),
        received_at=at)

def test_warm_builder_does_not_overwrite_current_chart_and_recovers_next_bar(monkeypatch):
    monkeypatch.delenv('IG_CHART_PRICE_TICK_FALLBACK_AFTER_SEC',raising=False)
    monkeypatch.setenv('IG_PRICE_TICK_M5_FALLBACK','true')
    m,s=setup();start=datetime(2026,11,19,tzinfo=UTC)
    m._health['XAU/USD'].last_completed_m5_at=start-timedelta(minutes=5)
    tick(m,start,100);tick(m,start+timedelta(minutes=4),101)
    m._health['XAU/USD'].last_completed_m5_at=start
    tick(m,start+timedelta(minutes=5),102)
    assert not s.writes
    tick(m,start+timedelta(minutes=9),103)
    tick(m,start+timedelta(minutes=10,seconds=1),104)
    assert len(s.writes)==1
    candle=s.writes[0]
    assert candle.timestamp==start+timedelta(minutes=5)
    assert candle.open==102 and candle.close==103
    assert m._health['XAU/USD'].last_price_fallback_m5_at==candle.timestamp

def test_disabled_fallback_never_persists_ticks(monkeypatch):
    monkeypatch.setenv('IG_PRICE_TICK_M5_FALLBACK','false')
    m,s=setup();start=datetime(2026,11,19,tzinfo=UTC)
    tick(m,start);tick(m,start+timedelta(minutes=5))
    assert not s.writes

@pytest.mark.parametrize('raw,status,blocked',[
    (None,'UNKNOWN',True),('garbage','UNKNOWN',True),('','UNKNOWN',True),
    ('0','REALTIME',False),('false','REALTIME',False),
    ('1','DELAYED',True),('15','DELAYED',True)])
def test_unknown_delay_is_distinct_but_never_live(raw,status,blocked):
    assert _delay_status(raw)==status
    assert _delayed_price(raw) is blocked

def test_unknown_delay_remains_blocked_for_executable_quote():
    m,s=setup();at=datetime(2026,11,19,tzinfo=UTC)
    tick(m,at,delay=None)
    status=next(x for x in m.statuses(now=at) if x['symbol']=='XAU/USD')
    assert status['delay_status']=='UNKNOWN'
    assert status['delayed_price'] is True
