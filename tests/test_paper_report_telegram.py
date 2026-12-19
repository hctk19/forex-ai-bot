from datetime import UTC, datetime
import json
import sqlite3

from market_analyst import paper_report_telegram as reports


def test_schedule_keeps_trading_windows_and_quiet_hours():
    monday = datetime(2026, 12, 14, 3, tzinfo=reports.ISTANBUL)
    start, end = reports._last_window(monday)
    assert (start.day, start.hour, end.day, end.hour) == (11, 20, 12, 0)
    weekday = datetime(2026, 12, 10, 8, 3, tzinfo=reports.ISTANBUL)
    start, end = reports._last_window(weekday)
    assert (start.hour, end.hour) == (4, 8)


def test_publish_sent_once_and_preserves_quiet_hours(tmp_path, monkeypatch):
    monkeypatch.setenv(reports.FLAG, "true")
    monkeypatch.setenv("V2_TELEGRAM_ENABLED", "true")
    path = tmp_path / "paper.db"
    data = {"day": "2026-12-09", "candidates": {"unique_candidates": 3},
            "paper": {"opened": 1, "closed": 1, "total_r": 1, "profit_factor": None,
                      "max_drawdown_r": 0, "ambiguous": 0,
                      "early_stop_m5": {"measured": 1, "unknown": 0, "stops": 0}},
            "extra_shadow": {"opened": 0, "closed": 0, "mean_r": None},
            "entry_validation": {"first": {"closed": 0}, "forward": {"closed": 0}}}
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE phase5_daily_reports(day,kind,payload)")
        db.execute("INSERT INTO phase5_daily_reports VALUES(?, 'FINAL', ?)", (data["day"], json.dumps(data)))
    sent = []
    def notify(message, **kwargs):
        sent.append(message)
        return True
    quiet = datetime(2026, 12, 9, 22, 30, tzinfo=UTC)
    reports.publish(path, quiet, notify)
    assert sent == []
    now = datetime(2026, 12, 10, 5, 3, tzinfo=UTC)
    reports.publish(path, now, notify)
    reports.publish(path, now, notify)
    assert len(sent) == 2
    assert "günlük rapor" in sent[0]
    assert "04:00" in sent[1] and "08:00" in sent[1]


def test_shadow_report_lists_opens_closes_and_excludes_end_boundary(tmp_path):
    path = tmp_path / "paper.db"
    with sqlite3.connect(tmp_path / "phase3_simple_v1.sqlite3") as db:
        db.executescript("""CREATE TABLE phase3_pairs(trade_id,baseline_open,seen_at);
            CREATE TABLE v3_paper_trades(id,symbol,side,opened_at,closed_at,status,net_r,entry,original_stop,tp1);
            INSERT INTO phase3_pairs VALUES(1,0,'2026-12-10T02:00:00+00:00');
            INSERT INTO phase3_pairs VALUES(2,1,'2026-12-10T05:00:00+00:00');
            INSERT INTO v3_paper_trades VALUES(1,'EUR/USD','BUY','2026-12-10T02:00:00+00:00',
                '2026-12-10T04:00:00+00:00','CLOSED',0.5,1.2,1.1,1.3);
            INSERT INTO v3_paper_trades VALUES(2,'XAU/USD','BUY','2026-12-10T05:00:00+00:00',
                NULL,'TRACKING',NULL,2000,1900,2200);
        """)
    start = datetime(2026, 12, 10, 4, tzinfo=reports.ISTANBUL)
    message = reports._shadow_text(path, start, start + reports.FOUR_HOURS)
    assert "1 kayıtlı aday | 1 açılış | 1 kesin kapanış" in message
    assert "05:00 #1 EUR/USD BUY açıldı" in message
    assert "07:00 #1 EUR/USD BUY kapandı | +0.50R" in message
    assert "XAU/USD" not in message


def test_unconfirmed_send_is_not_automatically_duplicated(tmp_path):
    now = datetime(2026, 12, 10, 5, tzinfo=UTC)
    calls = []
    def notify(message, **kwargs):
        calls.append(message)
        return False
    with sqlite3.connect(tmp_path / "ledger.db") as db:
        db.execute("CREATE TABLE paper_report_telegram(report_key PRIMARY KEY,attempted_at,status)")
        for _ in range(2):
            reports._claim_and_deliver(db, "DAILY:example", now, lambda: "example", notify)
        assert calls == ["example"]
        assert db.execute("SELECT status FROM paper_report_telegram").fetchone()[0] == "UNCONFIRMED"


def test_daily_shows_failed_validation_and_separate_forward_spread_sample():
    data = {"day": "2026-12-21", "candidates": {"unique_candidates": 4},
            "paper": {"opened": 0, "closed": 0, "total_r": 0, "profit_factor": None,
                      "max_drawdown_r": 0, "ambiguous": 0, "early_stop_m5": {"measured": 0, "unknown": 0}},
            "extra_shadow": {"opened": 2, "closed": 1, "mean_r": -1},
            "entry_validation": {"first": {"closed": 20, "total_r": -12},
                                 "forward": {"closed": 20, "total_r": -3}, "status": "CRITERIA_NOT_MET"},
            "spread_stop_v1": {"keep": {"opened": 1, "closed": 0, "mean_r": None},
                               "skip": {"opened": 1, "closed": 1, "mean_r": -1},
                               "validation": {"status": "INSUFFICIENT_SAMPLE"}}}
    message = reports._daily_text(data)
    assert "bağımsız 20/20 -3.00R" in message and "ölçütü sağlanmadı" in message
    assert "elenecek 1 kapanış ort. -1.00R" in message and "yetersiz örneklem" in message
