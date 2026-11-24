"""Independent strategy diagnostics and PAPER delivery accounting."""
from datetime import timedelta
from dataclasses import replace
import sqlite3
import pytest
from market_analyst import app
from market_analyst.memory import AnalysisMemory
from market_analyst.agents.runtime import PaperJournal
from market_analyst.agents.family_gate import finalize_snapshot
from market_analyst.family_diagnostics import summary
from market_analyst.family_strategies import propose
from market_analyst.telegram_status import status_text
from market_analyst.models import Timeframe
from test_independent_family_strategies import snapshot,batch,NOW

def test_paper_notice_resets_no_signal_window_without_live_delivery(tmp_path):
    memory=AnalysisMemory(tmp_path/"main.db")
    start=NOW-timedelta(hours=4)
    memory.record_no_signal_scan(start,assets=48,telegram_sent=0,payload={"pipeline":{"paper_opened":0,"paper_telegram_sent":0}})
    memory.record_no_signal_scan(NOW,assets=48,telegram_sent=0,payload={"pipeline":{"paper_opened":1,"paper_telegram_sent":1}})
    assert memory.prepare_no_signal_report(NOW) is None

def test_opened_but_failed_paper_notice_is_not_hidden_by_reset(tmp_path):
    memory=AnalysisMemory(tmp_path/"main.db")
    start=NOW-timedelta(hours=4)
    for at in (start,NOW):
        memory.record_no_signal_scan(at,assets=48,telegram_sent=0,payload={"pipeline":{"paper_opened":1,"paper_telegram_sent":0}})
    result=memory.prepare_no_signal_report(NOW)
    assert result is not None and result["pipeline"]["paper_opened"]==2

def test_paper_report_does_not_claim_zero_live_signals_or_require_disabled_ai():
    result=app._render_no_signal_report(dict(
        window_started_at=(NOW-timedelta(hours=4)).isoformat(),
        window_ended_at=NOW.isoformat(),scan_count=10,assets=48,
        pipeline=dict(paper_opened=1,paper_telegram_sent=0)))
    assert "PAPER açılan: 1" in result
    assert "Gönderilen gerçek BUY/SELL: 0" not in result
    assert "AI/web incelemeye seçilen:" not in result
    assert "/nedenyok" in result

def test_confirmed_plan_checks_preserve_existing_plan():
    p=propose(snapshot(),now=NOW)
    assert p["accepted"] and all(v is True for v in p["evidence"]["checks"].values())

def test_diagnostics_identify_missing_breakout_without_changing_admission():
    data=snapshot()
    bars=list(data.series[Timeframe.M5].candles)
    bars[-1]=replace(bars[-1],open=100.25,close=100.4)
    series=dict(data.series);series[Timeframe.M5]=replace(series[Timeframe.M5],candles=bars)
    p=propose(replace(data,series=series),now=NOW)
    assert not p["accepted"]
    assert p["evidence"]["checks"]["trigger_break"] is False

def test_readonly_report_retains_actual_trade_counts_before_new_diagnostics(tmp_path,monkeypatch):
    monkeypatch.setenv("V3_REFERENCE_DEMO_ENABLED","true")
    path=tmp_path/"main.db";j=PaperJournal(path,team_lab=False)
    r=finalize_snapshot(snapshot(),now=NOW,journal=j,calendar_batch=batch(),news_sources_verified=True)
    assert r["paper_opened"]
    with sqlite3.connect(path) as db:
        s=summary(db,NOW)
        assert s["paper_opened"]==1 and s["paper_active"]==1 and s["paper_telegram_sent"]==0
        db.execute("DELETE FROM v3_family_diagnostics");db.commit()
    text=status_text(path,"/nedenyok",now=NOW)
    assert "Acilan=1" in text and "Telegram basarili=0" in text
    assert "Ayrintili kosul kaydi henuz yok" in text

def test_repeated_scans_count_evaluations_not_independent_trades(tmp_path,monkeypatch):
    monkeypatch.setenv("V3_REFERENCE_DEMO_ENABLED","true")
    path=tmp_path/"main.db";j=PaperJournal(path,team_lab=False)
    for n in range(2):
        finalize_snapshot(snapshot(),now=NOW,journal=j,calendar_batch=batch(),news_sources_verified=True)
    with sqlite3.connect(path) as db:
        s=summary(db,NOW)
    assert s["evaluations"]==2 and s["paper_opened"]==1

def test_index_outside_entry_window_does_not_claim_missing_opening_data():
    p=propose(snapshot("GER40"),now=NOW)
    assert p["reason"]=="STRATEGY_OPENING_RANGE_UNAVAILABLE"
    assert p["evidence"]["checks"]["index_session_window"] is False
    assert p["evidence"]["checks"]["opening_range_data"] is None
