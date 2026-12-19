from datetime import UTC, date, datetime, timedelta
import json
import sqlite3

from market_analyst import phase5_daily as daily
from market_analyst import phase4_exit


NOW = datetime(2026, 12, 10, 1, 15, tzinfo=UTC)
STEP = timedelta(minutes=5)


def record(i, opened, closed, value, base=None):
    return (i, opened, closed, value, base)


def test_cohorts_use_closure_order_and_strict_new_open_boundary():
    opened = NOW - timedelta(hours=3)
    records = [record(i, opened, NOW + timedelta(minutes=i), .5) for i in range(20)]
    boundary = NOW + timedelta(minutes=19)
    records.extend([
        record(98, boundary - STEP, boundary + STEP, 100),
        record(99, boundary, boundary + STEP, 100),
    ])
    records.extend(record(100+i, boundary + STEP, boundary + timedelta(hours=1, minutes=i), .5)
                   for i in range(20))
    result = daily.review_windows(reversed(records))
    assert result["first"]["trade_ids"] == list(range(20))
    assert result["forward"]["trade_ids"] == list(range(100, 120))
    assert result["forward_after"] == boundary.isoformat()
    assert result["status"] == "REVIEW_ELIGIBLE"
    assert daily.review_windows(records[:-1])["status"] == "INSUFFICIENT_SAMPLE"


def test_paired_review_is_based_on_delta_for_both_windows():
    t = NOW - STEP
    first = [record(i, t, NOW, -.5, -1) for i in range(20)]
    second = [record(i, NOW + STEP, NOW + 2*STEP, -1, -.25) for i in range(20, 40)]
    result = daily.review_windows(first+second, paired=True)
    assert result["first"]["mean_delta_r"] == .5
    assert result["forward"]["mean_delta_r"] == -.75
    assert result["status"] == "CRITERIA_NOT_MET"


def initialize(path):
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE v3_paper_trades (
                id INTEGER PRIMARY KEY,symbol,opened_at,closed_at,status,net_r,last_bar,
                observed_bars,measurement_since);
            CREATE TABLE v3_paper_events (id INTEGER PRIMARY KEY,trade_id,event,detail);
        """)


def insert_trade(db, tid, symbol, opened, closed, result, first, last, bars, status="CLOSED"):
    fmt = lambda value: value.isoformat() if value else None
    db.execute("INSERT INTO v3_paper_trades VALUES(?,?,?,?,?,?,?,?,?)",
               (tid, symbol, fmt(opened), fmt(closed), status, result, fmt(last), bars, fmt(first)))


def test_daily_counts_paired_shadow_and_istanbul_closures(tmp_path):
    main = tmp_path / "main.sqlite3"
    shadow = tmp_path / "phase3_simple_v1.sqlite3"
    initialize(main)
    initialize(shadow)
    local_midnight = datetime(2026, 12, 9, 21, tzinfo=UTC)
    with sqlite3.connect(main) as db:
        # Opened yesterday, stopped today; today's closure but not today's opening.
        insert_trade(db, 1, "EUR/USD", local_midnight-STEP, local_midnight+STEP, -1, None, None, 0)
        opened = local_midnight + timedelta(hours=3)
        insert_trade(db, 2, "NAS100", opened, opened+2*STEP, -1, opened, opened+STEP, 2)
        db.execute("INSERT INTO v3_paper_events VALUES(1,2,'CLOSED','exit=SL')")
        insert_trade(db, 3, "XAU/USD", opened, opened+STEP, None, opened, opened, 1, "AMBIGUOUS")
        phase4_exit.initialize(db)
        db.execute("CREATE TABLE v3_exit_trials(trade_id, policy, opened_at, closed_at, net_r, status)")
        phase4_exit.admit(db, 2, opened, {"providers":{"5m":"ig"}})
        for policy, result in (("baseline",-1),("partial_1r",.5)):
            db.execute("INSERT INTO v3_exit_trials VALUES(?,?,?,?,?,'CLOSED')",
                       (2, policy, opened.isoformat(), (opened+2*STEP).isoformat(), result))
    with sqlite3.connect(shadow) as db:
        db.execute("""CREATE TABLE phase3_pairs(candidate_id PRIMARY KEY, family,baseline_open,shadow_state,
                    evidence,candle_at,seen_at,trade_id)""")
        detail = json.dumps({"baseline":{"blockers":["A", "A", "B"],
                             "checks":{"m5_body":False,"mtf_alignment":True}}, "shadow":{"reason":"RISK"}})
        insert_trade(db, 1, "EUR/USD", opened, opened+STEP, .5, None, None, 0)
        insert_trade(db, 2, "EUR/USD", opened, opened+STEP, .9, None, None, 0)
        for i, baseline, state, trade_id in ((1,0,"SHADOW_OPEN",1),(2,1,"SHADOW_OPEN",2),(3,0,"VETO",None)):
            candle = opened + (i-2)*STEP
            db.execute("INSERT INTO phase3_pairs VALUES(?,?,?,?,?,?,?,?)",
                       (i,"forex",baseline,state,detail,candle.isoformat(),(candle+STEP).isoformat(),trade_id))
    with sqlite3.connect(main) as db:
        report = daily.daily_report(db, main, date(2026, 12, 10), NOW)
    assert report["paper"]["opened"] == report["paper"]["closed"] == 2
    assert report["paper"]["ambiguous"] == 1
    assert report["paper"]["max_drawdown_r"] == 2
    assert report["paper"]["early_stop_m5"] == {"stops":1,"measured":1,"unknown":1,"rate":1}
    assert report["candidates"]["unique_candidates"] == 3
    assert report["candidates"]["baseline_vetoes"] == {"A":2,"B":2}
    assert report["candidates"]["shadow_vetoes"] == {"RISK":1}
    assert report["candidates"]["baseline_failed_checks"] == {"m5_body":2}
    assert report["extra_shadow"]["opened"] == 1
    assert report["extra_shadow"]["mean_r"] == .5
    assert report["entry_validation"]["first"]["trade_ids"] == [1]
    assert report["families"]["forex"]["candidates"]["unique_candidates"] == 3
    assert report["exit_validation"]["partial_1r"]["first"]["mean_delta_r"] == 1.5


def test_first15_with_straddling_stop_and_discontinuous_path():
    start = NOW.replace(second=5)
    first = NOW + STEP
    last = NOW + 3*STEP
    row = dict(opened_at=start.isoformat(), closed_at=(last+STEP).isoformat(),
               measurement_since=first.isoformat(), last_bar=last.isoformat(),
               observed_bars=3, net_r=-1, status="CLOSED", exit_detail="exit=SL")
    assert daily._early_stop(row, NOW + 5*STEP) == "unknown"
    row.update(exit_detail="exit=TP1", net_r=1)
    assert daily._early_stop(row, NOW + 5*STEP) == "no_stop"
    row["observed_bars"] = 2
    assert daily._early_stop(row, NOW + 5*STEP) == "unknown"


def test_publish_is_restart_safe_and_skips_weekend(tmp_path, caplog):
    path = tmp_path / "main.sqlite3"
    initialize(path)
    monday = datetime(2026, 12, 14, 1, tzinfo=UTC)
    with caplog.at_level("INFO"):
        daily.publish(path, monday)
        daily.publish(path, monday + STEP)
    assert caplog.text.count("PAPER_PHASE5_DAILY |") == 2
    with sqlite3.connect(path) as db:
        rows = db.execute("SELECT day,kind,payload FROM phase5_daily_reports ORDER BY day").fetchall()
    assert [(r[0],r[1]) for r in rows] == [("2026-12-11","FINAL"),("2026-12-14","PREVIEW")]
    assert json.loads(rows[0][2])["candidates"]["unique_candidates"] is None
    assert json.loads(rows[1][2])["complete"] is False


def test_spread_comparison_uses_only_forward_decisions_and_known_results():
    def trade(i, keep, status="CLOSED", end=NOW-STEP):
        detail = {"shadow": {"evidence": {"spread_stop_v1": {"keep": keep}}}}
        return dict(id=i, status=status, net_r=i, opened_at=(NOW-2*STEP).isoformat(),
                    closed_at=end.isoformat(), pair_detail=json.dumps(detail) if keep is not None else "{}")
    sample = [trade(1, True), trade(2, False), trade(3, None), trade(4, True, "AMBIGUOUS"),
              trade(5, False, end=NOW), trade(6, "false")]
    r = daily._spread_trial(sample, NOW)
    assert r["keep"] == dict(opened=2, closed=1, ambiguous=1, total_r=1, mean_r=1)
    assert r["skip"] == dict(opened=2, closed=1, ambiguous=0, total_r=2, mean_r=2)
    assert r["validation"]["first"]["trade_ids"] == [1]
    assert r["validation"]["status"] == "INSUFFICIENT_SAMPLE"
