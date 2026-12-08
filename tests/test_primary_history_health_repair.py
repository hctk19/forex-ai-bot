from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from market_analyst.assets import get_asset_profile
from market_analyst.candle_health import SECONDS
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.family_strategies import _validated
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.market_groups import reference_health, repair_reference_snapshot
from market_analyst.models import Candle, Timeframe
from market_analyst.scan_health import enrich

NOW = datetime(2026,11,30,15,20,tzinfo=UTC)
SYMBOLS = ('XAU/USD','XAG/USD','WTI','BRENT','NATGAS','NAS100','SPX500','US30',
           'GER40','FRA40','EU50','UK100','JPN225','HK50','AUS200')


def bars(tf,count=64):
    step=SECONDS[tf]
    end=datetime.fromtimestamp((int(NOW.timestamp())//step-1)*step,UTC)
    return tuple(Candle(end-timedelta(seconds=step*(count-i-1)),100.,101.,99.,100.2) for i in range(count))


def snapshot(symbol,broken=Timeframe.H1):
    series={}
    for tf in SECONDS:
        values=bars(tf)
        if tf==broken:
            values=values[:-2]+values[-1:]
        series[tf]=CandleSeries(symbol,tf,values,'ig',NOW)
    return MultiTimeframeData(symbol,series,NOW)


def provider(tmp_path):
    store=CommodityCandleStore(database_url='',sqlite_path=tmp_path/'canonical.db')
    ig=NS(configured=True,candle_store=store)
    def seed_hourly(symbol,**kw):
        store.upsert(symbol,Timeframe.H1,bars(Timeframe.H1),source='IG_REST')
    ig.repair_hourly_tail=Mock(side_effect=seed_hourly)
    ig.repair_intraday_gap=Mock()
    return NS(ig=ig,refresh_m5=Mock()),ig,store


def test_fresh_m5_and_h1_latest_cannot_hide_a_missing_hour():
    snap=snapshot('XAU/USD')
    h=reference_health(snap,NOW)
    assert all(row['fresh'] for row in h.values())
    assert not h['1h']['valid']
    assert h['1h']['recent_gaps'][0]['missing_bars']==1
    assert _validated(snap,NOW)[1]=='STRATEGY_RECENT_DATA_GAP_1h'
    out=enrich({'assets':{'XAU/USD':{'health':h}}},NS(),NOW)
    assert out['data_coverage']['current_data']==0
    assert out['data_coverage']['unresolved_data']==1


@pytest.mark.parametrize('symbol',SYMBOLS)
def test_non_fx_hour_gap_uses_existing_ig_hourly_repair_before_analysis(tmp_path,symbol):
    router,ig,store=provider(tmp_path)
    old=snapshot(symbol)
    fixed,report=repair_reference_snapshot(get_asset_profile(symbol),router,old,NOW,{})
    ig.repair_hourly_tail.assert_called_once()
    ig.repair_intraday_gap.assert_not_called()
    assert report['status']=='REFRESHED'
    assert report['repaired_timeframes']==['1h']
    assert _validated(fixed,NOW)[1] is None
    assert old.series[Timeframe.H1].candles!=fixed.series[Timeframe.H1].candles
    assert old.series[Timeframe.M5] is fixed.series[Timeframe.M5]
    assert all(b in bars(Timeframe.H1) for b in fixed.series[Timeframe.H1].candles)


def test_complete_canonical_m5_repairs_hourly_without_http(tmp_path):
    router,ig,store=provider(tmp_path)
    store.upsert('XAU/USD',Timeframe.M5,bars(Timeframe.M5,100),source='IG_STREAM')
    fixed,report=repair_reference_snapshot(get_asset_profile('XAU/USD'),router,snapshot('XAU/USD'),NOW,{})
    assert report['status']=='REFRESHED'
    ig.repair_hourly_tail.assert_not_called()
    assert _validated(fixed,NOW)[1] is None


def test_complete_canonical_m15_repairs_hourly_without_http(tmp_path):
    router, ig, store = provider(tmp_path)
    store.upsert('NAS100', Timeframe.M15, bars(Timeframe.M15), source='IG_REST')
    fixed, report = repair_reference_snapshot(
        get_asset_profile('NAS100'), router, snapshot('NAS100'), NOW, {})
    assert report['status'] == 'REFRESHED'
    ig.repair_hourly_tail.assert_not_called()
    assert _validated(fixed, NOW)[1] is None


def test_repair_failure_stays_unresolved_and_keeps_original(tmp_path):
    router,ig,store=provider(tmp_path)
    ig.repair_hourly_tail.side_effect=None
    old=snapshot('XAG/USD')
    fixed,report=repair_reference_snapshot(get_asset_profile('XAG/USD'),router,old,NOW,{})
    assert fixed is old
    assert report['status']=='PRIMARY_REPAIR_UNRESOLVED'
    assert _validated(fixed,NOW)[1]=='STRATEGY_RECENT_DATA_GAP_1h'


def test_price_family_mismatch_never_fills_a_gap(tmp_path):
    router,ig,store=provider(tmp_path)
    wrong=tuple(replace(b,open=b.open*100,high=b.high*100,low=b.low*100,close=b.close*100) for b in bars(Timeframe.H1))
    ig.repair_hourly_tail.side_effect=lambda symbol,**kw:store.upsert(symbol,Timeframe.H1,wrong,source='IG_REST')
    old=snapshot('XAU/USD')
    fixed,report=repair_reference_snapshot(get_asset_profile('XAU/USD'),router,old,NOW,{})
    assert fixed is old
    assert report['status']=='PRIMARY_REPAIR_UNRESOLVED'


def test_hourly_network_repairs_are_bounded_per_family(tmp_path):
    router,ig,store=provider(tmp_path)
    attempts={}
    for symbol in ('NAS100','SPX500','US30'):
        repair_reference_snapshot(get_asset_profile(symbol),router,snapshot(symbol),NOW,attempts)
    assert ig.repair_hourly_tail.call_count==2
    assert attempts['primary_network:indices']==2


def test_closed_broker_does_not_request_history(tmp_path):
    router,ig,store=provider(tmp_path)
    ig._scan_market_states={'XAU/USD':dict(status='CLOSED',checked_at=NOW.isoformat())}
    old=snapshot('XAU/USD')
    fixed,report=repair_reference_snapshot(get_asset_profile('XAU/USD'),router,old,NOW,{})
    assert fixed is old and report['status']=='BROKER_CLOSED'
    ig.repair_hourly_tail.assert_not_called()


def test_healthy_snapshot_needs_no_repair_or_history_http(tmp_path):
    router,ig,store=provider(tmp_path)
    old=snapshot('XAU/USD',broken=None)
    fixed,report=repair_reference_snapshot(get_asset_profile('XAU/USD'),router,old,NOW,{})
    assert fixed is old and report['status']=='NOT_NEEDED'
    ig.repair_hourly_tail.assert_not_called()


def test_silver_repair_uses_only_documented_display_scale(tmp_path):
    router,ig,store=provider(tmp_path)
    raw=tuple(replace(b,open=b.open*100,high=b.high*100,low=b.low*100,close=b.close*100) for b in bars(Timeframe.H1))
    ig.repair_hourly_tail.side_effect=lambda symbol,**kw:store.upsert(symbol,Timeframe.H1,raw,source='IG_REST')
    fixed,report=repair_reference_snapshot(get_asset_profile('XAG/USD'),router,snapshot('XAG/USD'),NOW,{})
    assert report['status']=='REFRESHED'
    assert fixed.series[Timeframe.H1].candles[-1].close==pytest.approx(100.2)
    assert _validated(fixed,NOW)[1] is None


def test_incomplete_m5_bucket_never_invents_missing_h1(tmp_path):
    router,ig,store=provider(tmp_path)
    ig.repair_hourly_tail.side_effect=None
    missing=datetime(2026,11,30,13,30,tzinfo=UTC)
    source=tuple(b for b in bars(Timeframe.M5,100) if b.timestamp!=missing)
    store.upsert('XAU/USD',Timeframe.M5,source,source='IG_STREAM')
    old=snapshot('XAU/USD')
    fixed,report=repair_reference_snapshot(get_asset_profile('XAU/USD'),router,old,NOW,{})
    assert fixed is old
    assert report['status']=='PRIMARY_REPAIR_UNRESOLVED'


@pytest.mark.parametrize('symbol',SYMBOLS)
@pytest.mark.parametrize('side',('BUY','SELL'))
def test_all_non_fx_planners_can_admit_a_confirmed_setup_without_mocking_gates(symbol,side):
    from market_analyst.instrument_strategies import propose
    at=(NOW.replace(hour=0,minute=15) if symbol=='AUS200' else
        NOW.replace(hour=2,minute=0) if symbol in {'JPN225','HK50'} else NOW)
    series={}
    for tf,seconds in SECONDS.items():
        end=datetime.fromtimestamp(int(at.timestamp())//seconds*seconds,UTC)
        values=[]
        for i in range(80):
            close=100+i*.004
            values.append(Candle(end-timedelta(seconds=seconds*(80-i)),close-.02,close+.3,close-.3,close))
        if tf==Timeframe.M5:
            values[-2]=replace(values[-2],open=100.6,high=100.65,low=100.,close=100.3)
            values[-1]=replace(values[-1],open=100.3,high=100.9,low=100.15,close=100.8)
        else:
            values[30]=replace(values[30],high=105.)
        if side=='SELL':
            values=[replace(b,open=200-b.open,high=200-b.low,low=200-b.high,close=200-b.close) for b in values]
        series[tf]=CandleSeries(symbol,tf,values,'verified_closed_fixture',at)
    result=propose(MultiTimeframeData(symbol,series,at),now=at)
    assert result['accepted'], result
    assert result['side']==side
    assert result['evidence']['net_rr']>=get_asset_profile(symbol).minimum_rr


def test_brent_m15_uses_complete_native_ig_m5_even_with_exhausted_budget(tmp_path):
    router,ig,_=provider(tmp_path)
    old=snapshot('BRENT',broken=Timeframe.M15)
    fixed,result=repair_reference_snapshot(get_asset_profile('BRENT'),router,old,NOW,
                                           {'energy':2,'primary_network:energy':2})
    assert result['status']=='REFRESHED'
    assert result['repaired_timeframes']==['15m']
    assert _validated(fixed,NOW)[1] is None
    ig.repair_intraday_gap.assert_not_called()


def test_missing_native_m5_member_does_not_synthesize_m15(tmp_path):
    router,ig,_=provider(tmp_path)
    old=snapshot('BRENT',broken=Timeframe.M15)
    m5=old.series[Timeframe.M5]
    # The missing quarter starts at 14:45. Remove one of its three M5 members.
    incomplete=tuple(b for b in m5.candles if b.timestamp != NOW.replace(hour=14,minute=45))
    old=replace(old,series={**old.series,Timeframe.M5:replace(m5,candles=incomplete)})
    fixed,result=repair_reference_snapshot(get_asset_profile('BRENT'),router,old,NOW,
                                           {'primary_network:energy':2})
    assert fixed is old
    assert result['remaining_error']=='STRATEGY_RECENT_DATA_GAP_15m'
    ig.repair_intraday_gap.assert_not_called()


def test_forex_uses_contiguous_direct_ig_m15_before_network(tmp_path,monkeypatch):
    from market_analyst.forex_history import repair, recent_valid
    router,ig,store=provider(tmp_path)
    monkeypatch.setenv('V3_INSTRUMENT_STRATEGIES_ENABLED','true')
    old=snapshot('EUR/USD',broken=Timeframe.M15).series[Timeframe.M15].candles
    store.upsert('EUR/USD',Timeframe.M15,bars(Timeframe.M15),source='IG_REST')
    fixed,repaired=repair(router,'EUR/USD',Timeframe.M15,old,64,now=NOW)
    assert repaired and recent_valid(fixed,900,NOW)
    ig.repair_intraday_gap.assert_not_called()
