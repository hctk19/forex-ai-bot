"""Regression tests for the forward-only Phase 3 path audit."""
from datetime import UTC, datetime, timedelta
import json
import sqlite3

import pytest

from market_analyst import phase3_path as audit
from market_analyst.models import Candle
from market_analyst.phase3_lab import Phase3Lab

START = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
STEP = timedelta(minutes=5)


def bar(i, *, low=99.6, high=100.4, mark=100):
    return Candle(timestamp=START + STEP * i, open=mark, low=low, high=high, close=100)


def setup_lab(tmp_path, monkeypatch, *, side="BUY", seconds=15):
    monkeypatch.setenv(audit.FLAG, "true")
    lab = Phase3Lab(tmp_path / "paper.sqlite3")
    stop, target = (99, 102) if side == "BUY" else (101, 98)
    review = json.dumps(dict(entry_audit=dict(source="ig", cost_evidence=dict(applied=True, spread=.2))))
    with sqlite3.connect(lab.path) as db:
        db.execute("""INSERT INTO v3_paper_trades
            (id,symbol,side,opened_at,entry,original_stop,stop,tp1,review_json,friction,status)
            VALUES(1,'EUR/USD',?,?,100,?,?,?,?,0.02,'TRACKING')""",
            (side, (START + timedelta(seconds=seconds)).isoformat(), stop, stop, target, review))
        audit.run(db, audit.admit, 1)
    return lab


def observe(lab, bars, provider="ig"):
    lab._observe("EUR/USD", provider, bars, bars[-1].timestamp + STEP)
    with sqlite3.connect(lab.path) as db:
        return db.execute("""SELECT a.status,a.reason,a.net_r,t.status,t.net_r FROM phase3_path_v1 a
            JOIN v3_paper_trades t ON t.id=a.trade_id""").fetchone()


@pytest.mark.parametrize("side,first,later", [
    ("BUY", bar(0, low=99.05), bar(1, low=98, mark=98.2)),
    ("SELL", bar(0, high=100.95), bar(1, high=102, mark=101.8)),
    ("BUY", bar(0, high=102.2), bar(1, high=102.5)),
])
def test_entry_touch_excludes_either_sign_without_rewriting_control(tmp_path, monkeypatch, side, first, later):
    lab = setup_lab(tmp_path, monkeypatch, side=side)
    result = observe(lab, [first, later])
    assert result[:4] == ("AMBIGUOUS", "ENTRY_BAR_TOUCH_UNORDERED", None, "CLOSED")
    assert result[4] is not None
    assert observe(lab, [first, later]) == result
    with sqlite3.connect(lab.path) as db:
        report = audit.report(db)
    assert report["control_closed_audit_ambiguous"] == 1
    assert report["paired_closed"] == 0


def test_terminal_exit_precedes_later_gap(tmp_path, monkeypatch):
    lab = setup_lab(tmp_path, monkeypatch)
    row = observe(lab, [bar(0), bar(1, high=103), bar(3, low=98)])
    assert row[:2] == ("CLOSED", "TP1")
    assert row[2] == pytest.approx(1.98 / 1.02)
    assert row[3:] == ("AMBIGUOUS", None)


@pytest.mark.parametrize("bars,provider,reason", [
    ([bar(1, low=98)], "ig", "MISSING_M5"),
    ([bar(0), bar(2, low=98)], "ig", "MISSING_M5"),
    ([bar(0)], "other", "PRICE_SOURCE_CHANGED"),
    ([bar(0), bar(1, low=98, high=103)], "ig", "SAME_BAR_TP_SL"),
])
def test_unverified_paths_stay_out_of_returns(tmp_path, monkeypatch, bars, provider, reason):
    lab = setup_lab(tmp_path, monkeypatch)
    assert observe(lab, bars, provider)[:3] == ("AMBIGUOUS", reason, None)


def test_exact_boundary_and_restart_match_control_stop_gap(tmp_path, monkeypatch):
    lab = setup_lab(tmp_path, monkeypatch, seconds=0)
    assert observe(lab, [bar(0)])[0] == "TRACKING"
    restarted = Phase3Lab(tmp_path / "paper.sqlite3")
    result = observe(restarted, [bar(1, mark=98.5, low=98)])
    assert result[:2] == ("CLOSED", "SL")
    assert result[2] == result[4] < -1
    with sqlite3.connect(lab.path) as db:
        assert audit.report(db)["paired_mean_delta_r"] == 0


def test_disabled_by_default_and_audit_failure_isolated(monkeypatch):
    monkeypatch.delenv(audit.FLAG, raising=False)
    with sqlite3.connect(":memory:") as db:
        audit.run(db, audit.initialize)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='phase3_path_v1'").fetchone()
        monkeypatch.setenv(audit.FLAG, "true")
        db.execute("CREATE TABLE control(v)")
        db.execute("INSERT INTO control VALUES(1)")
        audit.run(db, audit.admit, 1)  # deliberately missing audit table
        assert db.execute("SELECT v FROM control").fetchone() == (1,)
