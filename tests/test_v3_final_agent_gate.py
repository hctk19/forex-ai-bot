"""Final V3 authority, real adapters/journal, and isolated PAPER notifications."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
import json
import sqlite3
import pytest
from market_analyst import app
from market_analyst.models import Decision, SetupQuality, MarketRegime
from market_analyst.agents import final_gate
from market_analyst.agents.runtime import CalendarBatch, PaperJournal

@pytest.fixture
def setup(monkeypatch, tmp_path):
    now = datetime.now(UTC)
    snapshot = {
        "verified": True, "source": "test verified export", "observed_at": now.isoformat(),
        "equity": 10000, "account_currency": "USD",
        "instruments": {"EUR/USD": {
            "verified": True, "source": "test contract export", "observed_at": now.isoformat(),
            "value_currency": "USD", "quantity_unit": "IG_CONTRACT",
            "value_per_price_unit": 100000, "quantity_step": .01,
            "minimum_quantity": .01, "maximum_quantity": 10,
            "estimated_slippage": .00001, "extra_cost_price_units": 0,
            "costs_verified": True,
        }},
    }
    path = tmp_path / "risk.json"
    path.write_text(json.dumps(snapshot))
    monkeypatch.setenv("V3_RISK_SNAPSHOT_PATH", str(path))
    monkeypatch.setenv("V2_TELEGRAM_ENABLED", "true")
    monkeypatch.delenv("V3_POSITION_NOTEBOOK_PATH", raising=False)
    analysis = NS(
        asset="EUR/USD", decision=Decision.BUY, setup_quality=SetupQuality.A_PLUS,
        regime=MarketRegime.STRONG_TREND, confidence=80,
        review_context={"timeframe_trends": {"1h": {"direction": "bullish"}}},
        trade_idea=NS(reference_price=1.1, entry_low=1.0999, entry_high=1.1001,
                      invalidation=1.09, targets=(1.13,), setup_atr=.01),
    )
    execution = NS(bid=1.0999, ask=1.1001, quote_timestamp=now)
    batch = CalendarBatch((), verified=True, start=now-timedelta(hours=1),
                          end=now+timedelta(days=1), fetched_at=now)
    journal = PaperJournal(tmp_path / "paper.db")
    # Upstream safety/execution checks are regression-tested separately.
    # This fixture isolates the hand-off into real V3 input adapters and agents.
    safety = NS(passed=True, hard_blockers=(), soft_flags=())
    live = NS(passed=True, blockers=(), details={})
    monkeypatch.setattr(final_gate, "assess_signal_safety", Mock(return_value=safety))
    monkeypatch.setattr(final_gate, "assess_live_execution", Mock(return_value=live))
    return NS(now=now, analysis=analysis, execution=execution, batch=batch,
              journal=journal, safety=safety, live=live)

def finalize(s):
    return final_gate.finalize_candidate(
        s.analysis, s.execution, now=s.now, journal=s.journal,
        calendar_batch=s.batch, news_sources_verified=True,
    )

def statuses(s):
    with sqlite3.connect(s.journal.path) as db:
        return db.execute("SELECT status FROM v3_paper_notifications ORDER BY trade_id").fetchall()

def test_full_agent_approval_opens_and_sends_only_paper_once(setup):
    s = setup
    result = finalize(s)
    assert result["decision"] == "PAPER_CANDIDATE"
    assert result["paper_opened"] is True
    assert result["live_trading_allowed"] is result["telegram_live_signal_allowed"] is False
    assert len(result["findings"]) == 7
    notify = Mock(return_value=True)
    assert s.journal.deliver_notifications(notify, s.now) == {"attempted": 1, "sent": 1, "failed": 0}
    text = notify.call_args.args[0]
    assert "TEST / PAPER" in text and "GERÇEK İŞLEM SİNYALİ DEĞİLDİR" in text
    assert "Broker emri gönderilmedi" in text
    assert notify.call_args.kwargs["decision"] == "PAPER_BUY"
    assert finalize(s)["paper_opened"] is False
    assert s.journal.deliver_notifications(notify, s.now)["attempted"] == 0
    assert notify.call_count == 1
    notebook = s.journal.export_notebook(now=s.now).read_text(encoding="utf-8-sig")
    assert "EUR/USD" in notebook and "PAPER_TELEGRAM_SENT" in notebook

@pytest.mark.parametrize("failure", ["calendar", "risk", "stale", "news", "spread", "trend"])
def test_missing_or_rejected_agent_inputs_never_open_or_queue(setup, monkeypatch, failure):
    s = setup
    if failure == "calendar":
        s.batch = CalendarBatch(())
    elif failure == "risk":
        monkeypatch.delenv("V3_RISK_SNAPSHOT_PATH")
    elif failure == "stale":
        s.execution.quote_timestamp -= timedelta(minutes=1)
    elif failure == "news":
        s.batch.verified = False
    elif failure == "spread":
        s.execution.ask = 1.109
    elif failure == "trend":
        s.analysis.review_context["timeframe_trends"]["1h"]["direction"] = "bearish"
    result = finalize(s)
    assert result["decision"] == "WAIT"
    assert not result.get("paper_opened")
    assert s.journal.metrics()["open"] == 0
    assert statuses(s) == []

@pytest.mark.parametrize("failure", ["hard", "soft", "execution", "manual", "quality", "journal"])
def test_final_gate_never_bypasses_unresolved_safety(setup, failure):
    s = setup
    if failure == "hard":
        s.safety.hard_blockers = ("HARD_RISK",)
    elif failure == "soft":
        s.safety.soft_flags = ("FORMER_AI_EXCEPTION",)
    elif failure == "execution":
        s.live.passed = False
    elif failure == "manual":
        s.live.details["manual_price_verification_required"] = True
    elif failure == "quality":
        s.analysis.setup_quality = SetupQuality.B
    original = s.journal
    if failure == "journal":
        s.journal = None
    assert finalize(s)["decision"] == "WAIT"
    assert original.metrics()["open"] == 0

@pytest.mark.parametrize("outcome", [False, RuntimeError("transport error")])
def test_failed_notice_is_not_marked_sent_or_replayed(setup, outcome):
    s = setup
    finalize(s)
    notify = Mock(side_effect=outcome) if isinstance(outcome, Exception) else Mock(return_value=outcome)
    assert s.journal.deliver_notifications(notify, s.now) == {"attempted": 1, "sent": 0, "failed": 1}
    assert statuses(s) == [("FAILED",)]
    assert s.journal.deliver_notifications(notify, s.now)["attempted"] == 0

def test_restart_preserves_pending_and_sent_notice_state(setup):
    s = setup
    finalize(s)
    restarted = PaperJournal(s.journal.path)
    notify = Mock(return_value=True)
    assert restarted.deliver_notifications(notify, s.now)["sent"] == 1
    assert PaperJournal(s.journal.path).deliver_notifications(notify, s.now)["attempted"] == 0

def test_stale_pending_notice_is_not_delivered(setup):
    s = setup
    finalize(s)
    notify = Mock(return_value=True)
    assert s.journal.deliver_notifications(notify, s.now+timedelta(minutes=3))["attempted"] == 0
    assert statuses(s) == [("EXPIRED",)]
    notify.assert_not_called()

def test_app_routes_ai_disabled_to_agents_and_paper_delivery(setup, monkeypatch):
    s = setup
    provider = NS(final_execution_quality=Mock(return_value=s.execution))
    notify = Mock(return_value=True)
    monkeypatch.setattr(app, "_notify", notify)
    reviewer, researcher = Mock(), Mock()
    counts, qualities = app._empty_scan_counts(), {"A+": 0, "A": 0, "B": 0}
    result = app._finalize_pending_analyses(
        [{"analysis": s.analysis, "snapshot": "snapshot"}],
        reviewer=reviewer, researcher=researcher, ai_required=True, web_required=True,
        memory=None, cooldown=None, counts=counts, quality_counts=qualities,
        provider=provider, paper_only_without_final_ai=True,
        paper_journal=s.journal, calendar_batch=s.batch, news_sources_verified=True,
    )
    provider.final_execution_quality.assert_called_once_with("snapshot")
    reviewer.review_candidate.assert_not_called()
    researcher.research_candidate.assert_not_called()
    assert result["paper_opened"] == result["paper_telegram_sent"] == 1
    assert result["trade_ai_approved"] == result["telegram_sent"] == 0
    assert counts["WAIT"] == 1 and counts["BUY"] == 0
    assert notify.call_args.kwargs["decision"] == "PAPER_BUY"

def test_journal_and_notice_queue_commit_atomically(setup, monkeypatch):
    from market_analyst.agents import notifications
    s = setup
    monkeypatch.setattr(notifications, "paper_notification_text",
                        Mock(side_effect=ValueError("invalid approval")))
    with pytest.raises(ValueError):
        finalize(s)
    assert s.journal.metrics()["open"] == 0
    assert statuses(s) == []
