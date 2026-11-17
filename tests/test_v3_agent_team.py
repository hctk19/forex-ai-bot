"""Forward paper experiment isolation and eight-role peer feedback."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import sqlite3
import pytest
from market_analyst.agents.core import Candidate
from market_analyst.agents.supervisor import review_candidate
from market_analyst.agents.runtime import PaperJournal
from market_analyst.agents.lab import AgentLab, POLICIES
from market_analyst.models import Candle

NOW = datetime(2026, 11, 18, 0, tzinfo=UTC)

@pytest.fixture
def candidate():
    return Candidate('EUR/USD', 'BUY', 100, 99, 103, 99.98, 100.02,
        regime='strong_trend', trend='bullish', atr=1, news_status='verified_clear',
        equity=1000, contract_value_per_price_unit=1, quantity_step=.01,
        minimum_quantity=.01, maximum_quantity=10, quantity_unit='DEMO_PRICE_UNIT',
        reference_only=True, confidence=74)

def test_eight_roles_exchange_and_preserve_veto(candidate):
    c = replace(candidate, news_status='unknown')
    r = review_candidate(c)
    assert r['decision'] == 'WAIT'
    team = r['collaboration']
    assert len(team['agents']) == len(set(team['agents'])) == 8
    messages = team['rounds'][1]['messages']
    assert any(m['sender']=='macro_news' and m['recipient']=='strategy' for m in messages)
    assert messages[-1]['action'] == 'WAIT'
    assert team['llm_calls'] == 0 and not team['automatic_policy_promotion']

def test_loss_feedback_produces_experiment_not_live_override(candidate):
    c = replace(candidate, paper_metrics={'cohort':{'sample':2, 'mean_r':-1}})
    r = review_candidate(c)
    messages = r['collaboration']['rounds'][1]['messages']
    assert any(m['issue']=='NEGATIVE_MATCHED_COHORT' for m in messages)
    assert any(m['issue']=='FILTER_HYPOTHESES' for m in messages)
    assert r['decision'] == 'PAPER_CANDIDATE'
    assert not r['live_trading_allowed']

def test_forward_lanes_are_independent_and_never_queue_telegram(tmp_path, candidate):
    lab = AgentLab(tmp_path/'main.db')
    lab.consider(candidate, review_candidate(candidate), NOW)
    assert lab.report()['lanes']['baseline']['open'] == 1
    assert lab.report()['lanes']['confidence_72']['open'] == 1
    assert lab.report()['lanes']['stop_atr_125']['open'] == 0
    for policy in POLICIES:
        with sqlite3.connect(lab.path(policy)) as db:
            assert db.execute('SELECT count(*) FROM v3_paper_notifications').fetchone()[0] == 0

def test_confidence_filter_uses_actual_candidate_value(tmp_path, candidate):
    lab = AgentLab(tmp_path/'main.db')
    c = replace(candidate, confidence=70, stop=98.5)
    lab.consider(c, review_candidate(c), NOW)
    assert lab.report()['lanes']['confidence_72']['open'] == 0
    assert lab.report()['lanes']['stop_atr_125']['open'] == 1

def test_rejected_candidate_never_starts_an_experiment(tmp_path, candidate):
    lab = AgentLab(tmp_path/'main.db')
    c = replace(candidate, news_status='unknown')
    lab.consider(c, review_candidate(c), NOW)
    assert not list(tmp_path.glob('v3_team_*.db'))

def test_main_observer_advances_experiments_without_changing_baseline(tmp_path, candidate):
    main = PaperJournal(tmp_path/'main.db')
    r = review_candidate(candidate)
    assert main.open(candidate, r, NOW)
    main.consider_team_experiments(candidate, r, NOW)
    bar = Candle(NOW+timedelta(hours=6), 100, 101, 98, 100)
    main.observe(candidate.symbol, (bar,), NOW+timedelta(hours=7))
    report = AgentLab(main.path).report()
    assert main.metrics()['sample'] == 1
    assert report['lanes']['baseline']['closed'] == 1
    assert report['lanes']['confidence_72']['closed'] == 1
    assert report['automatic_promotion'] is False
    main.observe(candidate.symbol, (bar,), NOW+timedelta(hours=7))
    assert AgentLab(main.path).report()['lanes']['baseline']['closed'] == 1

def test_cohort_uses_same_symbol_side_regime_and_resolved_only(tmp_path, candidate):
    journal = PaperJournal(tmp_path/'main.db', team_lab=False)
    assert journal.open(candidate, review_candidate(candidate), NOW)
    journal.observe(candidate.symbol, (Candle(NOW+timedelta(minutes=5), 100, 101, 98, 100),), NOW+timedelta(minutes=10))
    assert journal.feedback(candidate.symbol, 'BUY', 'strong_trend')['cohort']['sample'] == 1
    assert journal.feedback(candidate.symbol, 'BUY', 'strong_trend')['cohort']['mean_r'] == -1
    assert journal.feedback(candidate.symbol, 'SELL', 'strong_trend')['cohort']['sample'] == 0
    assert journal.feedback(candidate.symbol, 'BUY', 'range')['cohort']['sample'] == 0

def test_peer_sessions_persist_on_restart(tmp_path, candidate):
    path = tmp_path/'main.db'
    journal = PaperJournal(path)
    journal.record_review(review_candidate(candidate), NOW)
    PaperJournal(path)
    with sqlite3.connect(path) as db:
        saved = json.loads(db.execute('SELECT review_json FROM v3_agent_team_sessions').fetchone()[0])
    assert len(saved['collaboration']['agents']) == 8

def test_notebook_contains_forward_report_without_fake_history(tmp_path):
    journal = PaperJournal(tmp_path/'main.db')
    text = journal.export_notebook(now=NOW).read_text(encoding='utf-8-sig')
    assert 'AJAN DENEY RAPORU' in text
    assert 'FORWARD_PAPER_EXPERIMENTS' in text
    assert journal.metrics()['sample'] == 0

def test_proposal_requires_forward_sample_and_never_promotes(tmp_path):
    lab = AgentLab(tmp_path/'main.db')
    assert lab.report()['proposals'] == []
    for policy in POLICIES:
        j = PaperJournal(lab.path(policy), team_lab=False)
        value = .5 if policy=='confidence_72' else -.2
        with sqlite3.connect(j.path) as db:
            for i in range(40):
                db.execute("INSERT INTO v3_paper_trades(symbol,side,opened_at,status,net_r,review_json) VALUES (?,?,?,'CLOSED',?,?)",
                           ('TEST','BUY',(NOW+timedelta(hours=i)).isoformat(),value,'{}'))
    report = lab.report()
    assert report['proposals'][0]['policy'] == 'confidence_72'
    assert report['proposals'][0]['status'] == 'REQUIRES_NEW_FORWARD_VALIDATION'
    assert report['automatic_promotion'] is False
    assert not report['profitability_verified']
