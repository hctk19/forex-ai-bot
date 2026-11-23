"""Observed quote evidence and identical-entry exit trials; no network or broker orders."""
from dataclasses import replace
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
import json,sqlite3
import pytest
from market_analyst.agents.core import Candidate
from market_analyst.agents.runtime import PaperJournal
from market_analyst.agents.supervisor import review_candidate
from market_analyst.agents.family_gate import finalize_snapshot
from market_analyst.paper_costs import normalize_quote,apply_quote,capture_quote
from market_analyst.exit_trials import report,POLICIES
from market_analyst.telegram_status import status_text
from market_analyst.models import Candle,Timeframe
from test_independent_family_strategies import snapshot,batch,NOW

def raw(now=NOW,**changes):
    data=dict(bid=100.79,offer=100.81,timestamp=now,new_entry_allowed=True,
              delay_status='UNKNOWN',delayed_price=True,provider='test_observed')
    return dict(data,**changes)

def candidate(side='BUY',second=None,**changes):
    c=Candidate('EUR/USD',side,100,99 if side=='BUY' else 101,
        102 if side=='BUY' else 98,100,100,regime='strong_trend',
        trend='bullish' if side=='BUY' else 'bearish',atr=1,
        news_status='verified_clear',equity=1000,contract_value_per_price_unit=1,
        quantity_step=.000001,minimum_quantity=.000001,maximum_quantity=10000,
        quantity_unit='DEMO_PRICE_UNIT',reference_only=True,confidence=80,
        target2=second,strategy_id='family_v2_forex',
        strategy_evidence=dict(setup='test',net_rr=2.,minimum_rr=1.6))
    return replace(c,**changes)

@pytest.mark.parametrize('changes,reason',[
    ({'timestamp':NOW-timedelta(seconds=31)},'QUOTE_STALE_OR_FUTURE'),
    ({'timestamp':NOW+timedelta(seconds=1)},'QUOTE_STALE_OR_FUTURE'),
    ({'timestamp':NOW.replace(tzinfo=None)},'QUOTE_TIMESTAMP_UNVERIFIED'),
    ({'bid':True},'QUOTE_BID_ASK_INVALID'),
    ({'bid':float('nan')},'QUOTE_BID_ASK_INVALID'),
    ({'offer':99},'QUOTE_BID_ASK_INVALID'),
    ({'new_entry_allowed':False},'QUOTE_MARKET_NOT_OPEN'),
    ({'bid':10000,'offer':10001},'QUOTE_PRICE_FAMILY_MISMATCH'),
])
def test_quote_guards_do_not_invent_a_valid_quote(changes,reason):
    result=normalize_quote(raw(**changes),snapshot(),NOW)
    assert not result['available'] and result['reason']==reason

def test_unknown_delay_keeps_observed_spread_distinct_from_verified_costs():
    evidence=normalize_quote(raw(),snapshot(),NOW)
    assert evidence['available'] and evidence['delay_status']=='UNKNOWN'
    assert evidence['spread']==pytest.approx(.02)
    assert evidence['costs_verified'] is False
    c=replace(candidate(),entry=100.8)
    actual,audit=apply_quote(c,evidence)
    assert actual.entry==100.81
    assert audit['fill_model']=='OBSERVED_SPREAD_DELAY_UNKNOWN'
    assert actual.costs_verified is False

@pytest.mark.parametrize('symbol,scale',[('XAG/USD',.01),('BRENT',.01),('WTI',.01),('NATGAS',.001)])
def test_only_known_commodity_quote_scales_are_normalized(symbol,scale):
    data=snapshot(symbol)
    value=data.get(Timeframe.M5).candles[-1].close
    evidence=normalize_quote(raw(bid=(value-.01)/scale,offer=(value+.01)/scale),data,NOW)
    assert evidence['available'] and evidence['scale']==scale
    assert evidence['spread']==pytest.approx(.02)

def test_known_delayed_quote_is_not_applied_as_current_paper_entry():
    q=normalize_quote(raw(delay_status='DELAYED'),snapshot(),NOW)
    c=replace(candidate(),entry=100.8)
    actual,e=apply_quote(c,q)
    assert actual.entry==c.entry and not e['applied']

def test_drift_from_setup_vetoes_entry_instead_of_using_stale_fill():
    q=normalize_quote(raw(bid=102,offer=102.02),snapshot(),NOW)
    c=replace(candidate(),entry=100.8)
    actual,e=apply_quote(c,q)
    assert e['entry_veto'] and actual.entry==c.entry

def test_provider_failure_logs_metadata_without_secret_exception():
    provider=NS(ig=NS(execution_quality=Mock(side_effect=RuntimeError('SECRET_TOKEN'))))
    evidence=capture_quote(provider,snapshot(),NOW,allow_http=True)
    assert evidence['reason']=='QUOTE_FETCH_FAILED'
    assert 'SECRET_TOKEN' not in json.dumps(evidence)

def test_gate_applies_observed_quote_and_saves_exact_audit(monkeypatch,tmp_path):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    provider=NS(ig=NS(stream=NS(paper_quote=lambda *a,**k:raw())))
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False)
    r=finalize_snapshot(snapshot(),now=NOW,journal=j,calendar_batch=batch(),
                        news_sources_verified=True,provider=provider)
    assert r['paper_opened'],r
    with sqlite3.connect(path) as db:
        entry,review_json=db.execute('SELECT entry,review_json FROM v3_paper_trades').fetchone()
        stored=json.loads(review_json)
        assert entry==100.81
        assert stored['entry_audit']['cost_evidence']['spread_observed']
        assert db.execute('SELECT count(*) FROM v3_exit_trials').fetchone()[0]==3
        assert db.execute('SELECT count(*) FROM v3_paper_notifications').fetchone()[0]==1
    before=path.read_bytes()
    assert 'gecikme=UNKNOWN' in status_text(path,'/maliyetler',now=NOW)
    assert 'kayit=1' in status_text(path,'/cikislar',now=NOW)
    assert path.read_bytes()==before

def open_trade(path,c):
    j=PaperJournal(path,team_lab=False)
    review=review_candidate(c)
    assert review['decision']=='PAPER_CANDIDATE',review
    assert j.open(c,review,NOW)
    return j

def mirror(bar,side):
    return bar if side=='BUY' else replace(bar,open=200-bar.open,high=200-bar.low,low=200-bar.high,close=200-bar.close)

@pytest.mark.parametrize('side',['BUY','SELL'])
def test_baseline_matches_main_and_paired_exit_improvements_are_same_entry_only(tmp_path,side):
    path=tmp_path/'main.db';j=open_trade(path,candidate(side))
    b1=mirror(Candle(NOW+timedelta(minutes=5),100,101.3,99.5,100.8),side)
    b2=mirror(Candle(NOW+timedelta(minutes=10),100.5,100.9,99.4,99.7),side)
    b3=mirror(Candle(NOW+timedelta(minutes=15),99.7,100,98.5,99),side)
    j.observe('EUR/USD',[b1],NOW+timedelta(minutes=10))
    # Restart and replay a duplicate bar cannot realize a second partial.
    j=PaperJournal(path,team_lab=False)
    j.observe('EUR/USD',[b1,b2],NOW+timedelta(minutes=15))
    with sqlite3.connect(path) as db:
        r=report(db)
        assert r['matched_closed']==0
        assert r['arms']['baseline']['open']==1
    j.observe('EUR/USD',[b1,b2,b3],NOW+timedelta(minutes=20))
    with sqlite3.connect(path) as db:
        r=report(db)
        assert r['matched_closed']==1 and not r['automatic_promotion']
        assert r['arms']['baseline']['total_r']==-1
        assert r['arms']['partial_1r']['total_r']==.5
        assert r['arms']['breakeven_1r']['total_r']==0
        assert r['arms']['partial_1r']['paired_mean_delta_r']==1.5
        assert db.execute('SELECT net_r FROM v3_paper_trades').fetchone()[0]==-1

def test_intrabar_stop_and_new_protection_is_ambiguous_not_a_fake_win(tmp_path):
    path=tmp_path/'main.db';j=open_trade(path,candidate())
    j.observe('EUR/USD',[Candle(NOW+timedelta(minutes=5),100,101.5,98.8,100)],NOW+timedelta(minutes=10))
    with sqlite3.connect(path) as db:
        rows=dict(db.execute('SELECT policy,status FROM v3_exit_trials'))
        assert rows['baseline']=='CLOSED'
        assert rows['partial_1r']=='AMBIGUOUS' and rows['breakeven_1r']=='AMBIGUOUS'
        assert report(db)['matched_closed']==0

def test_original_partial_tp2_baseline_matches_main_accounting(tmp_path):
    path=tmp_path/'main.db';j=open_trade(path,candidate(second=103))
    bars=[Candle(NOW+timedelta(minutes=5),100,102.4,99.8,102),
          Candle(NOW+timedelta(minutes=10),102,103.2,100.5,103)]
    j.observe('EUR/USD',bars,NOW+timedelta(minutes=15))
    with sqlite3.connect(path) as db:
        actual=db.execute('SELECT net_r FROM v3_paper_trades').fetchone()[0]
        baseline=db.execute("SELECT net_r FROM v3_exit_trials WHERE policy='baseline'").fetchone()[0]
        assert actual==baseline==2.5

def test_unknown_old_history_does_not_get_retroactive_trials(tmp_path):
    path=tmp_path/'main.db'
    j=open_trade(path,replace(candidate(),strategy_id='legacy_v3',strategy_evidence={}))
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT count(*) FROM v3_exit_trials').fetchone()[0]==0
    j.observe('EUR/USD',[Candle(NOW+timedelta(minutes=5),100,100.2,98,99)],NOW+timedelta(minutes=10))
    with sqlite3.connect(path) as db:
        assert report(db)['registered']==0
        assert db.execute('SELECT count(*) FROM v3_paper_trades').fetchone()[0]==1

def test_loss_diagnostics_show_saved_evidence_without_reconstructing_past(tmp_path,caplog):
    import logging
    path=tmp_path/'main.db';j=open_trade(path,candidate())
    j.observe('EUR/USD',[Candle(NOW+timedelta(minutes=5),100,100.2,98,99)],NOW+timedelta(minutes=10))
    with caplog.at_level(logging.INFO):
        j.log_diagnostics()
        j.log_diagnostics()
    assert sum('V3_TRADE_AUDIT' in r.message for r in caplog.records)==1
    assert 'INSUFFICIENT_EXCURSION_EVIDENCE' in caplog.text
    assert 'causality_proven' in caplog.text

@pytest.mark.parametrize('side',['BUY','SELL'])
def test_observed_spread_exit_basis_is_identical_in_main_and_baseline(monkeypatch,tmp_path,side):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    market=snapshot(side=side)
    mid=market.get(Timeframe.M5).candles[-1].close
    quote=raw(bid=mid-.01,offer=mid+.01)
    provider=NS(ig=NS(stream=NS(paper_quote=lambda *a,**k:quote)))
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False)
    review=finalize_snapshot(market,now=NOW,journal=j,calendar_batch=batch(),
                            news_sources_verified=True,provider=provider)
    assert review['paper_opened'],review
    with sqlite3.connect(path) as db:
        stop=db.execute('SELECT original_stop FROM v3_paper_trades').fetchone()[0]
    bar=(Candle(NOW+timedelta(minutes=5),mid,mid+.1,stop-.1,stop)
         if side=='BUY' else Candle(NOW+timedelta(minutes=5),mid,stop+.1,mid-.1,stop))
    j.observe('EUR/USD',[bar],NOW+timedelta(minutes=10))
    with sqlite3.connect(path) as db:
        main=db.execute('SELECT net_r FROM v3_paper_trades').fetchone()[0]
        trial=db.execute("SELECT net_r FROM v3_exit_trials WHERE policy='baseline'").fetchone()[0]
    assert main==trial==pytest.approx(-1)

def test_sampling_clock_is_read_after_price_arrives_not_before_snapshot():
    received=NOW+timedelta(seconds=2)
    provider=NS(ig=NS(stream=NS(paper_quote=lambda *a,**k:raw(now=received))))
    q=capture_quote(provider,snapshot(),NOW,clock=lambda:received+timedelta(seconds=1))
    assert q['available'] and q['quote_age_seconds']==1
    assert q['at']==(received+timedelta(seconds=1)).isoformat()

def test_a_truly_future_quote_still_fails_after_clock_fix():
    provider=NS(ig=NS(stream=NS(paper_quote=lambda *a,**k:raw(now=NOW+timedelta(seconds=3)))))
    q=capture_quote(provider,snapshot(),NOW,clock=lambda:NOW+timedelta(seconds=2))
    assert q['reason']=='QUOTE_STALE_OR_FUTURE' and not q['available']

def test_rest_response_clock_is_evaluated_after_fetch():
    received=NOW+timedelta(seconds=2)
    quality=NS(bid=100.79,ask=100.81,quote_timestamp=received,provider='IG',market_open=True,delayed_price=False)
    provider=NS(ig=NS(execution_quality=lambda *a,**k:quality))
    q=capture_quote(provider,snapshot(),NOW,allow_http=True,clock=lambda:received)
    assert q['available'] and q['quote_age_seconds']==0

def test_admission_timestamp_and_calendar_are_rechecked_after_quote(monkeypatch,tmp_path):
    monkeypatch.setenv('V3_REFERENCE_DEMO_ENABLED','true')
    sampled=NOW+timedelta(seconds=2)
    provider=NS(ig=NS(stream=NS(paper_quote=lambda *a,**k:raw(now=sampled))))
    path=tmp_path/'main.db';j=PaperJournal(path,team_lab=False)
    result=finalize_snapshot(snapshot(),now=NOW,journal=j,calendar_batch=batch(),
        news_sources_verified=True,provider=provider,quote_clock=lambda:sampled)
    assert result['paper_opened'],result
    with sqlite3.connect(path) as db:
        assert db.execute('SELECT opened_at FROM v3_paper_trades').fetchone()[0]==sampled.isoformat()

def test_closed_stream_market_is_not_replaced_with_reference_fallback():
    http=Mock()
    provider=NS(ig=NS(stream=NS(paper_quote=lambda *a,**k:raw(new_entry_allowed=False)),
                     execution_quality=http))
    quote=capture_quote(provider,snapshot(),NOW,allow_http=True)
    http.assert_not_called()
    assert quote['entry_veto']
    _,evidence=apply_quote(candidate(),quote)
    assert evidence['entry_veto'] and not evidence['applied']

def test_closed_rest_market_vetoes_even_when_no_bid_ask_is_available():
    provider=NS(ig=NS(execution_quality=lambda *a,**k:NS(market_open=False)))
    quote=capture_quote(provider,snapshot(),NOW,allow_http=True)
    assert quote['reason']=='QUOTE_MARKET_NOT_OPEN' and quote['entry_veto']
