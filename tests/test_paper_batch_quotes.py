"""Batch quote access is read-only, bounded, and never manufactures timestamps/costs."""
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
import pytest
from market_analyst.paper_quotes import PaperQuoteCache,batch_timestamp
from market_analyst.paper_costs import capture_quote,normalize_quote
from market_analyst.ig_provider import IGRateLimited
from test_independent_family_strategies import snapshot,NOW

def detail(epic="FX.TEST",**changes):
    s=dict(bid=100.79,offer=100.81,updateTime=str(int(NOW.timestamp()*1000)),
           delayTime=0,marketStatus="TRADEABLE")
    s.update(changes)
    return dict(instrument=dict(epic=epic),snapshot=s)

def provider(symbols=("EUR/USD",),rows=None,mono=None):
    markets={s:NS(ig_epic=f"FX.{i}") for i,s in enumerate(symbols)}
    ig=NS(_markets=markets,_read_discovery=Mock(return_value=None),
          discover_market=Mock(return_value=None),
          _request=Mock(return_value=dict(marketDetails=rows or [detail("FX.0")])))
    cache=PaperQuoteCache(ig,symbols,monotonic=(lambda:mono[0]) if mono is not None else lambda:0)
    ig._paper_quote_cache=cache
    return ig,cache

def test_48_instruments_require_one_readonly_get_not_48_requests():
    symbols=tuple(f"S{i}" for i in range(48))
    ig,c=provider(symbols,rows=[detail(f"FX.{i}") for i in range(48)])
    for s in symbols:
        assert c.quote(s)["delay_status"]=="REALTIME"
    ig._request.assert_called_once()
    args,kw=ig._request.call_args
    assert args==("GET","/markets") and kw["version"]=="2"
    assert len(kw["params"]["epics"].split(","))==48
    assert not ig.discover_market.called

def test_ttl_renewal_drops_omitted_quotes_instead_of_reusing_them():
    clock=[0];ig,c=provider(mono=clock)
    assert c.quote("EUR/USD")
    ig._request.return_value={"marketDetails":[]}
    clock[0]=21
    assert c.quote("EUR/USD") is None
    assert ig._request.call_count==2

def test_discovery_is_bounded_and_rotates_failed_symbols():
    ig,c=provider(tuple(f"S{i}" for i in range(33)),mono=[0])
    ig._markets={}
    c.refresh()
    first={x.args[0] for x in ig.discover_market.call_args_list}
    assert len(first)==8
    ig.discover_market.reset_mock()
    c.next_discovery=0
    c.refresh()
    second={x.args[0] for x in ig.discover_market.call_args_list}
    assert len(second)==8 and not first & second

def test_rate_limit_waits_5_minutes_and_does_not_leak_exception(caplog):
    clock=[0];ig,c=provider(mono=clock)
    ig._request.side_effect=IGRateLimited("SECRET_TOKEN")
    assert c.quote("EUR/USD") is None
    clock[0]=299
    assert c.quote("EUR/USD") is None and ig._request.call_count==1
    assert "SECRET_TOKEN" not in caplog.text
    clock[0]=301
    c.quote("EUR/USD")
    assert ig._request.call_count==2

@pytest.mark.parametrize("value",[None,"14:59:00","2026-11-23T15:00:00Z",True,float("nan"),float("inf"),0])
def test_only_official_epoch_milliseconds_are_accepted(value):
    assert batch_timestamp({"updateTime":value}) is None

def test_epoch_is_utc_and_not_local_receive_time():
    assert batch_timestamp(detail()["snapshot"])==NOW

@pytest.mark.parametrize("delay,expected",[(0,"REALTIME"),(15,"DELAYED"),(None,"UNKNOWN"),(-1,"UNKNOWN"),("0","UNKNOWN"),(True,"UNKNOWN")])
def test_delay_is_known_only_from_nonnegative_numeric_provider_field(delay,expected):
    ig,c=provider(rows=[detail("FX.0",delayTime=delay)])
    assert c.quote("EUR/USD")["delay_status"]==expected

def test_batch_populates_missing_fx_quote_without_changing_live_execution():
    ig,c=provider()
    ig.execution_quality=Mock(side_effect=AssertionError("live gate must not be touched"))
    q=capture_quote(NS(ig=ig),snapshot(),NOW)
    assert q["available"] and q["delay_status"]=="REALTIME"
    assert q["provider"]=="ig_market_batch"
    assert q["costs_verified"] is False and q["commission_status"]=="UNKNOWN"
    assert q["slippage_status"]=="ASSUMED_NOT_MEASURED"
    ig.execution_quality.assert_not_called()

def test_batch_resolves_unknown_stream_delay_using_its_own_observed_quote():
    ig,c=provider()
    ig.stream=NS(paper_quote=lambda *a,**k:dict(
        bid=100.78,offer=100.82,timestamp=NOW,new_entry_allowed=True,delay_status="UNKNOWN"))
    q=capture_quote(NS(ig=ig),snapshot(),NOW)
    assert q["provider"]=="ig_market_batch" and q["bid"]==100.79

def test_batch_known_closed_veto_survives_missing_timestamp():
    ig,c=provider(rows=[detail("FX.0",marketStatus="CLOSED",updateTime=None)])
    q=capture_quote(NS(ig=ig),snapshot(),NOW)
    assert q["entry_veto"] and not q["available"]

def test_unknown_market_state_is_not_fabricated_as_closed():
    ig,c=provider(rows=[detail("FX.0",marketStatus=None)])
    q=capture_quote(NS(ig=ig),snapshot(),NOW)
    assert not q["available"] and not q.get("entry_veto")

def test_stale_or_other_market_cannot_fill_missing_quote():
    ig,c=provider(rows=[detail("UNREQUESTED")])
    q=capture_quote(NS(ig=ig),snapshot(),NOW)
    assert not q["available"]

@pytest.mark.parametrize("symbol,scale",[("EUR/USD",.0001),("EUR/JPY",.01)])
def test_batch_fx_pip_display_units_are_reconciled_with_actual_snapshot(symbol,scale):
    snap=snapshot(symbol)
    close=snap.get(__import__("market_analyst.models",fromlist=["Timeframe"]).Timeframe.M5).candles[-1].close
    raw=dict(bid=(close-.01)/scale,offer=(close+.01)/scale,timestamp=NOW,
             new_entry_allowed=True,delay_status="REALTIME",provider="ig_market_batch")
    q=normalize_quote(raw,snap,NOW)
    assert q["available"] and q["scale"]==scale
    assert q["spread"]==pytest.approx(.02)

def test_unknown_http_market_state_is_not_converted_to_false_closed_veto():
    ig=NS(execution_quality=Mock(return_value=NS(
        market_open=None,bid=None,ask=None,quote_timestamp=None,
        provider="IG",delayed_price=None)))
    q=capture_quote(NS(ig=ig),snapshot(),NOW,allow_http=True)
    assert not q["available"] and not q.get("entry_veto")

from market_analyst.paper_quotes import anchored_timestamp,clock_seconds
import market_analyst.paper_quotes as quote_module

def freeze_quotes(monkeypatch,now):
    class Frozen(datetime):
        @classmethod
        def now(cls,tz=None):
            return now if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(quote_module,"datetime",Frozen)

@pytest.mark.parametrize("offset",[0,-3600])
def test_time_only_batch_is_anchored_to_independent_v4_epoch(monkeypatch,offset):
    freeze_quotes(monkeypatch,NOW)
    local=(NOW-timedelta(seconds=offset)).strftime("%H:%M:%S")
    ig,c=provider(rows=[detail("FX.0",updateTime=local)])
    ig._request.side_effect=[
        dict(marketDetails=[detail("FX.0",updateTime=local)]),
        dict(snapshot=dict(updateTimestampUTC=NOW.timestamp()))]
    q=capture_quote(NS(ig=ig),snapshot(),NOW)
    assert q["available"] and q["quote_age_seconds"]==0
    assert q["timestamp_source"]=="IG_BATCH_CLOCK_ANCHORED_TO_V4_UTC"
    assert q["timestamp_date_status"]=="DATE_INFERRED_FROM_V4_ANCHOR"
    assert ig._request.call_count==2

@pytest.mark.parametrize("offset",[15,900,3600])
def test_anchor_does_not_fit_an_arbitrary_shift_to_old_prices(monkeypatch,offset):
    freeze_quotes(monkeypatch,NOW)
    clock=(NOW-timedelta(seconds=offset)).strftime("%H:%M:%S")
    ig,c=provider()
    ig._request.side_effect=[
        dict(marketDetails=[detail("FX.0",updateTime=clock)]),
        dict(snapshot=dict(updateTimestampUTC=NOW.timestamp()))]
    q=capture_quote(NS(ig=ig),snapshot(),NOW)
    assert not q["available"]

def test_missing_v4_anchor_keeps_wall_clock_unverified(monkeypatch):
    freeze_quotes(monkeypatch,NOW)
    ig,c=provider()
    ig._request.side_effect=[
        dict(marketDetails=[detail("FX.0",updateTime=NOW.strftime("%H:%M:%S"))]),
        dict(snapshot={})]
    q=capture_quote(NS(ig=ig),snapshot(),NOW)
    assert not q["available"]

def test_midnight_anchor_preserves_previous_day_and_staleness():
    anchor=datetime(2026,11,23,0,0,5,tzinfo=UTC)
    stamp=anchored_timestamp({"updateTime":"23:59:58"},(anchor,0))
    assert stamp==datetime(2026,11,22,23,59,58,tzinfo=UTC)
    old=anchored_timestamp({"updateTime":"23:50:00"},(anchor,0))
    assert (anchor-old).total_seconds()==605

@pytest.mark.parametrize("clock",["24:00:00","14:60:00","bad",None,"00:00"])
def test_invalid_time_only_clock_is_not_accepted(clock):
    assert clock_seconds(clock) is None

@pytest.mark.parametrize("value",["14:05:09.123","2026-11-23 14:05:09","2026/11/23 14:05:09","2026-11-23T14:05:09.123"])
def test_clock_with_date_or_fraction_preserves_provider_clock(value):
    assert clock_seconds(value)==14*3600+5*60+9


def test_closed_broker_state_survives_quote_retry_failure_without_reusing_price():
    from market_analyst.scan_health import enrich
    clock=[0]
    symbols=('EUR/USD','XAU/USD')
    ig,c=provider(symbols,rows=[detail(f'FX.{i}',marketStatus='CLOSED') for i in range(2)],mono=clock)
    c.refresh()
    received=datetime.fromisoformat(c.quotes['EUR/USD']['received_at'])
    ig._request.side_effect=IGRateLimited('local budget')
    clock[0]=21
    assert c.quote('EUR/USD') is None
    parent=NS(ig=ig)
    health=enrich({'assets':{s:{'health':{}} for s in symbols}},parent,received+timedelta(seconds=45))
    assert health['data_coverage']['broker_closed']==2
    assert health['data_coverage']['current_data']==0
    assert health['data_coverage']['all_resolved']
    ig._request.assert_called_with('GET','/markets',version='2',params={'epics':'FX.0,FX.1','filter':'SNAPSHOT_ONLY'})
    # Expired observations must no longer certify a closed market.
    assert enrich({'assets':{'EUR/USD':{'health':{}}}},parent,received+timedelta(seconds=301))['data_coverage']['unresolved_data']==1


def test_quote_preparation_order_does_not_discard_existing_evidence():
    from market_analyst.paper_quotes import prepare_quotes
    from market_analyst.ig_provider import IGMarketDataProvider
    class Broker(IGMarketDataProvider):
        @property
        def configured(self):return True
        def __init__(self):pass
    ig=Broker();parent=NS(ig=ig)
    prepare_quotes(parent,('EUR/USD','XAU/USD'))
    first=ig._paper_quote_cache
    first.quotes={'EUR/USD':{'market_status':'CLOSED'}}
    prepare_quotes(parent,('XAU/USD','EUR/USD'))
    assert ig._paper_quote_cache is first
    assert first.quotes['EUR/USD']['market_status']=='CLOSED'
