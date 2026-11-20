"""Non-FX refresh fairness and bounded observable paper diagnostics."""
from datetime import UTC, datetime, timedelta
import json
import sqlite3
import pytest
from market_analyst.assets import list_asset_profiles
from market_analyst.market_groups import refresh_scan_order,group_for
from market_analyst.telegram_status import market_diagnostics,status_text,authorized_command
from market_analyst.agents.runtime import PaperJournal

NOW=datetime(2026,11,20,tzinfo=UTC)

def test_every_instrument_scanned_and_all_ten_indices_receive_retry_priority():
    profiles=list_asset_profiles();seen=set()
    for scan in range(5):
        ordered=refresh_scan_order(profiles,NOW+timedelta(minutes=5*scan))
        assert len(ordered)==48
        assert {p.symbol for p in ordered}=={p.symbol for p in profiles}
        index_symbols=[p.symbol for p in ordered if group_for(p.symbol)=='indices']
        seen.update(index_symbols[:2])
    assert seen=={p.symbol for p in profiles if group_for(p.symbol)=='indices'}

def test_no_forex_profile_dropped_or_reordered_within_group():
    profiles=list_asset_profiles()
    ordered=refresh_scan_order(profiles,NOW)
    assert [p.symbol for p in ordered if group_for(p.symbol)=='forex']==[p.symbol for p in profiles if group_for(p.symbol)=='forex']

def test_report_includes_all_fifteen_nonfx_and_preserves_observed_counts():
    row={'group':'metals','decision':'BUY','stage':'waiting','blockers':['EXECUTION_GATE'],
         'health':{'5m':{'available':True,'fresh':False,'provider':'ig','candle_at':NOW.isoformat()}},
         'repair':{'status':'PROVIDER_REFRESH_NOT_CONFIRMED'}}
    payload={'assets':{'XAU/USD':row}}
    rows=[dict(at=NOW.isoformat(),payload=json.dumps(payload))]
    text='\n'.join(market_diagnostics(rows,payload))
    for p in list_asset_profiles():
        if group_for(p.symbol)!='forex':
            assert p.symbol+':' in text
    assert 'XAU/USD: tarama=1 yon=1 acilan=0 M5_uyari=1' in text
    assert 'EXECUTION_GATE:1' in text
    assert 'guncel acik pozisyon sayisi degildir' in text
    assert len(text)<6500

def test_empty_history_is_explicit_not_a_live_claim():
    assert 'Donem kaniti yok' in '\n'.join(market_diagnostics([],{}))

def test_piyasalar_command_remains_authorized():
    msg=dict(message=dict(chat={'id':123},date=NOW.timestamp(),text='/piyasalar'))
    assert authorized_command(msg,123,NOW.timestamp())=='/piyasalar'
    assert authorized_command(msg,456,NOW.timestamp()) is None

@pytest.mark.parametrize('command',['/piyasalar','/pozisyonlar'])
def test_new_reports_read_only_without_positions(tmp_path,command):
    path=tmp_path/'main.db';PaperJournal(path,team_lab=False)
    original=path.read_bytes()
    text=status_text(path,command,now=NOW)
    assert 'PAPER / DEMO' in text
    assert path.read_bytes()==original
    assert 'okunamiyor' not in text

def test_scan_history_is_bounded_to_last_24_hours(tmp_path):
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False)
    j.record_group_scan([],[],{},NOW-timedelta(days=2))
    j.record_group_scan([],[],{},NOW)
    text=status_text(path,'/piyasalar',now=NOW)
    assert 'son 24 saat icinden 1 kayit' in text

def test_positions_report_contains_resolved_stop_loss_evidence(tmp_path):
    from market_analyst.agents.core import Candidate
    from market_analyst.agents.supervisor import review_candidate
    from market_analyst.models import Candle
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False)
    candidate=Candidate(symbol='EURUSD',side='BUY',entry=1.1000,stop=1.0950,
        target=1.1110,bid=1.0999,ask=1.1001,regime='strong_trend',
        trend='bullish',news_status='verified_clear',equity=1000,
        contract_value_per_price_unit=100000,atr=.002)
    assert j.open(candidate,review_candidate(candidate),NOW)
    j.observe('EURUSD',(Candle(NOW+timedelta(minutes=5),1.1000,1.1002,1.0940,1.0945),),
        NOW+timedelta(minutes=10))
    text=status_text(path,'/pozisyonlar',now=NOW+timedelta(minutes=10))
    assert 'EURUSD BUY | CLOSED' in text
    assert 'exit=SL' in text
