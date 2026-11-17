"""Public fallback, reference-only simulation and no-AI production regressions."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
import json
import pytest
from market_analyst import calendar_sources as cs
from market_analyst.agents import reference_demo as demo
from market_analyst.agents import final_gate
from market_analyst.agents.runtime import PaperJournal, CalendarBatch, calendar_clearance
from market_analyst.agents.supervisor import review_candidate
from market_analyst.agents.notifications import paper_notification_text
from market_analyst.models import Decision, SetupQuality, MarketRegime, Timeframe
from tools.demo_selfcheck import run

NOW = datetime(2026, 11, 17, 12, tzinfo=UTC)
def rows():
    return [
        {"title": "Monday event", "country": "EUR", "date": "2026-11-16T08:00:00-05:00", "impact": "Low"},
        {"title": "Wednesday release", "country": "USD", "date": "2026-11-18T08:00:00-05:00", "impact": "High"},
        {"title": "Friday event", "country": "GBP", "date": "2026-11-20T08:00:00-05:00", "impact": "Medium"},
    ]
def parse(payload):
    return cs.parse_public_calendar(payload, start=NOW-timedelta(hours=1),
                                    end=NOW+timedelta(days=1), now=NOW)

def test_public_calendar_parses_timezone_and_covered_empty_period():
    batch = parse(rows())
    assert batch.verified
    assert calendar_clearance(batch, (), NOW) == ("verified_clear", False)

@pytest.mark.parametrize("problem", ["empty", "naive", "missing", "bad_impact", "stale_week", "invalid_currency"])
def test_calendar_never_calls_unverified_content_clear(problem):
    data = rows()
    if problem == "empty":
        data = []
    elif problem == "naive":
        data[0]["date"] = "2026-11-16T08:00:00"
    elif problem == "missing":
        del data[0]["country"]
    elif problem == "bad_impact":
        data[0]["impact"] = "mystery"
    elif problem == "stale_week":
        for row in data:
            row["date"] = "2026-11-02T08:00:00-05:00"
    else:
        data[0]["country"] = "123"
    with pytest.raises(ValueError):
        parse(data)

def test_public_high_impact_still_blocks():
    data = rows()
    data[0].update(date="2026-11-17T07:00:00-05:00", impact="High")
    batch = parse(data)
    assert calendar_clearance(batch, batch, NOW) == ("blocked", True)

def test_fmp_failure_uses_public_feed_and_does_not_retry_primary_each_scan(monkeypatch):
    monkeypatch.setattr(cs, "_public_cache", None)
    monkeypatch.setattr(cs, "_fmp_retry_at", None)
    fmp = NS(api_key="test", last_fetch_verified=False, fetch=Mock(return_value=()))
    monkeypatch.setattr(cs, "FinancialModelingPrepCalendarSource", lambda: fmp)
    response = Mock()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    response.read = Mock(return_value=json.dumps(rows()).encode())
    fetch = Mock(return_value=response)
    monkeypatch.setattr(cs, "urlopen", fetch)
    a = cs.fetch_calendar_batch(NOW-timedelta(hours=1), NOW+timedelta(days=1), now=NOW)
    b = cs.fetch_calendar_batch(NOW-timedelta(minutes=59), NOW+timedelta(days=1), now=NOW+timedelta(seconds=1))
    assert a.verified and b.verified
    assert fmp.fetch.call_count == fetch.call_count == 1
    assert b.fetched_at == NOW

@pytest.fixture
def reference(monkeypatch, tmp_path):
    monkeypatch.setenv("V3_REFERENCE_DEMO_ENABLED", "true")
    monkeypatch.setenv("V3_DEMO_EQUITY", "1000")
    analysis = NS(asset="EUR/USD", decision=Decision.BUY, setup_quality=SetupQuality.A_PLUS,
                  confidence=80, regime=MarketRegime.STRONG_TREND,
                  review_context={"timeframe_trends": {"1h": {"direction": "bullish"}}},
                  trade_idea=NS(reference_price=100., entry_low=99.9, entry_high=100.1,
                                invalidation=99., targets=(103.,), setup_atr=1.))
    bar = NS(timestamp=NOW-timedelta(minutes=6), close=100.)
    snapshot = NS(series={Timeframe.M5: True}, get=lambda tf: NS(candles=(bar,)))
    journal = PaperJournal(tmp_path/"paper.db")
    batch = CalendarBatch((), verified=True, start=NOW-timedelta(hours=1),
                          end=NOW+timedelta(days=1), fetched_at=NOW)
    return NS(analysis=analysis, snapshot=snapshot, journal=journal, batch=batch, bar=bar)

def build(s, **kwargs):
    return demo.build_candidate(s.analysis, s.snapshot, now=NOW, calendar_batch=s.batch,
                               related_events=(), news_sources_verified=True, journal=s.journal, **kwargs)

def test_reference_demo_has_disclosed_units_costs_and_no_broker_sizing(reference):
    c = build(reference)
    r = review_candidate(c)
    assert r["decision"] == "PAPER_CANDIDATE"
    assert r["reference_only"] is True
    assert c.quantity_unit == "DEMO_PRICE_UNIT" and c.costs_verified is False
    assert c.quote_age_seconds == 60
    assert not r["live_trading_allowed"] and not r["telegram_live_signal_allowed"]
    message = paper_notification_text(c, r, trade_id=1)
    assert "spread/kayma varsay�md�r" in message and "broker lotu de�ildir" in message

@pytest.mark.parametrize("failure", ["stale", "future", "missing_m5", "invalid_price", "invalid_atr", "bad_equity"])
def test_bad_reference_data_is_rejected(reference, monkeypatch, failure):
    s = reference
    if failure == "stale":
        s.bar.timestamp = NOW-timedelta(minutes=20)
    elif failure == "future":
        s.bar.timestamp = NOW
    elif failure == "missing_m5":
        s.snapshot.series = {}
    elif failure == "invalid_price":
        s.bar.close = float("nan")
    elif failure == "invalid_atr":
        s.analysis.trade_idea.setup_atr = 0
    else:
        monkeypatch.setenv("V3_DEMO_EQUITY", "nan")
    with pytest.raises(ValueError):
        build(s)

def test_live_candidate_never_inherits_reference_quote_age_tolerance(reference):
    c = replace(build(reference), reference_only=False)
    assert "STALE_QUOTE" in review_candidate(c)["blockers"]

def test_reference_does_not_waive_news_or_trend(reference):
    c = build(reference)
    assert "NEWS_STATUS_UNVERIFIED" in review_candidate(replace(c, news_status="unknown"))["blockers"]
    assert "TREND_NOT_ALIGNED" in review_candidate(replace(c, trend="bearish"))["blockers"]

def test_reference_gate_never_calls_broker_execution_check(reference, monkeypatch):
    monkeypatch.setattr(final_gate, "assess_signal_safety",
                        lambda _: NS(passed=True, hard_blockers=(), soft_flags=()))
    broker = Mock(side_effect=AssertionError("Broker execution must remain separate"))
    monkeypatch.setattr(final_gate, "assess_live_execution", broker)
    s = reference
    result = final_gate.finalize_candidate(
        s.analysis, None, now=NOW, journal=s.journal, snapshot=s.snapshot,
        calendar_batch=s.batch, news_sources_verified=True)
    assert result["paper_opened"] is True
    assert result['entry_audit']['reference_age_seconds'] == 60
    import sqlite3
    with sqlite3.connect(s.journal.path) as db:
        stored = json.loads(db.execute('SELECT review_json FROM v3_paper_trades').fetchone()[0])
    assert stored['entry_audit']['reference_candle_at'] == s.bar.timestamp.isoformat()
    assert stored['entry_audit']['assumed_costs'] is True
    broker.assert_not_called()

def test_context_resolution_is_narrow_and_requires_real_math():
    a = NS(confidence=80, trade_plan_validation=NS(is_valid=True,tp_rr_values=(1.8,)),
           review_context={"trend_alignment_score": 100, "trend_dominant_weight": 100,
                           "trend_opposing_weight": 0, "confirmation_tier": "STRONG_CONFIRMATION",
                           "target_micro_zone_selected_source": "H1 resistance"})
    assert final_gate._resolved_context(a, ("TARGET_MICRO_ZONE_BYPASS: verified",))
    assert not final_gate._resolved_context(a, ("CHASE_RSI: overextended",))
    a.trade_plan_validation.tp_rr_values = (1.15,)
    assert not final_gate._resolved_context(a, ("TARGET_MICRO_ZONE_BYPASS: verified",))

def test_isolated_selfcheck_exercises_agents_delivery_and_tracking():
    notify = Mock(return_value=True)
    result = run(notify=notify)
    assert result["agents_passed"] == 7 and result["tracking_closed"] == 1
    assert result["broker_orders"] == 0 and result["isolated"]
    assert "SELFTEST-SYNTHETIC" in notify.call_args.args[0]


