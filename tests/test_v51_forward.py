from datetime import UTC, datetime, timedelta
from contextlib import closing
import json
import sqlite3

from market_analyst import phase3_path, v51, phase5_daily
from market_analyst.agents.core import Candidate
from market_analyst.paper_report_telegram import _v51_lines
from market_analyst.phase3_lab import Phase3Lab

NOW = datetime(2026, 12, 22, 8, tzinfo=UTC)


def test_v51_isolated_audit_asof_and_frozen_risk(tmp_path, monkeypatch):
    monkeypatch.setenv(phase3_path.FLAG, "true")
    monkeypatch.setenv("PAPER_V51_ENABLED", "true")
    spec = dict(tick_size=.01, usd_loss_per_tick_one_lot=1,
                usd_profit_per_tick_one_lot=1, minimum_lot=.01, lot_step=.01)
    monkeypatch.setenv("V3_PAPER_USD_TICK_SPECS", json.dumps({"TEST": spec}))
    path = tmp_path / "main.db"
    lab = Phase3Lab(path)
    with closing(sqlite3.connect(lab.path)) as db, db:
        for i in range(1, 7):
            symbol = "MISSING" if i == 2 else "TEST"
            trade = Candidate(symbol=symbol, side="BUY", entry=100, stop=99, target=102,
                              bid=99.99, ask=100, equity=1000)
            db.execute("""INSERT INTO v3_paper_trades
                (id,symbol,side,opened_at,entry,original_stop,stop,tp1,review_json,friction,costs_verified,status)
                VALUES(?,?,'BUY',?,100,99,99,102,'{}',0,0,'TRACKING')""", (i,symbol,NOW.isoformat()))
            db.execute("INSERT INTO phase3_pairs VALUES(?,?,?,?,?,?,?,?,?)",
                       (str(i),symbol,"forex",NOW.isoformat(),NOW.isoformat(),int(i == 5),
                        "SHADOW_OPEN",i,"{}"))
            phase3_path.admit(db, i)
            if i == 6:  # legacy control only
                continue
            v51.admit(db, i, trade, dict(ratio=.20 if i==3 else .01, limit=.15))
            v51.admit(db, i, trade, dict(ratio=.2, limit=.15))
            db.execute("UPDATE phase3_path_v1 SET status=?,decision_at=?,net_r=? WHERE trade_id=?",
                       ("AMBIGUOUS" if i==4 else "CLOSED", (NOW+timedelta(minutes=5)).isoformat(),
                        -1 if i==3 else 2, i))
        monkeypatch.delenv("V3_PAPER_USD_TICK_SPECS")
        early = v51.report(db, NOW+timedelta(minutes=5))
        assert early["counts"]["pending"] == 5 and early["control"]["n"] == 0
        data = v51.report(db, NOW+timedelta(hours=1))
        assert data["risk"] == {"PASS":4, "UNKNOWN":1}
        assert data["counts"]["unresolved"] == 1
        assert data["control"]["n"] == 4 and data["spread"]["n"] == 3
        assert data["eligible"]["n"] == 2 and data["extra"]["n"] == 1
        assert data["eligible"]["observed_goal_met"] is None
        assert "yetersiz örneklem" in " ".join(_v51_lines(data))
        assert db.execute("SELECT COUNT(*) FROM v3_paper_trades WHERE status='TRACKING'").fetchone()[0] == 6
    assert phase5_daily._shadow(path, NOW, NOW+timedelta(hours=1))[-1] == data
    monkeypatch.setenv("PAPER_V51_ENABLED", "false")
    assert phase5_daily._shadow(path, NOW, NOW+timedelta(hours=1))[-1] is None
