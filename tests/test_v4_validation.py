from datetime import UTC, datetime, timedelta
import sqlite3

from market_analyst.v4_validation import initialize, record_additional, windows

NOW=datetime(2026,12,8,6,tzinfo=UTC)


def row(opened,closed,r,base=0,status='CLOSED'):
    return ((NOW+timedelta(minutes=opened)).isoformat(),
            (NOW+timedelta(minutes=closed)).isoformat(),r,base,status)


def test_forward_window_starts_after_first_cohort_is_fully_known():
    samples=[row(1,8,1),row(2,5,2),row(6,7,-4),row(9,12,1),row(10,13,1)]
    evidence=windows(samples,size=2,paired=True)
    assert evidence['first']['total_r']==3
    assert evidence['forward']['total_r']==2
    assert evidence['status']=='REVIEW_ELIGIBLE'
    assert not windows(samples[:4],size=2)['status']=='REVIEW_ELIGIBLE'
    assert windows(samples[:4]+[row(10,13,-2)],size=2)['status']=='NOT_VALIDATED'


def test_pending_trade_is_not_skipped_to_select_later_winners():
    samples=[row(1,3,1),row(2,4,None,status='PENDING'),row(5,9,2)]
    result=windows(samples,size=2)
    assert result['first']['closed']==1
    assert result['forward']['closed']==0
    assert result['status']=='COLLECTING'


def test_baseline_matches_are_durable_and_no_old_rows_are_backfilled():
    with sqlite3.connect(':memory:') as db:
        initialize(db,NOW)
        initialize(db,NOW+timedelta(hours=1))
        db.execute("""CREATE TABLE entry_observations(
            policy,symbol,candle_at,at,side,decision,opened,trade_id,blockers)""")
        for key, timestamp in [('old',NOW-timedelta(hours=1)),('fresh',NOW)]:
            db.executemany("INSERT INTO entry_observations VALUES(?,?,?,?,?,?,?,?,?)",[
                ('baseline','EUR/USD',key,timestamp.isoformat(),'WAIT','WAIT',0,None,'[]'),
                ('v4_pullback_context','EUR/USD',key,timestamp.isoformat(),'BUY','PAPER_CANDIDATE',1,1,'[]')])
            record_additional(db,'EUR/USD',key,NOW)
        db.execute("DELETE FROM entry_observations")
        assert db.execute("SELECT policy,trade_id,at FROM v4_entry_pairs").fetchall()==[
            ('v4_pullback_context',1,NOW.isoformat())]
        assert db.execute("SELECT started_at FROM v4_epoch").fetchone()==(NOW.isoformat(),)


def test_v4_command_is_read_only(tmp_path):
    from market_analyst.agents.runtime import PaperJournal
    from market_analyst.telegram_status import status_text
    path=tmp_path/'paper.db'
    PaperJournal(path,team_lab=False)
    before=path.read_bytes()
    assert 'İlk V4 deney taraması bekleniyor' in status_text(path,'/v4',now=NOW)
    assert path.read_bytes()==before
