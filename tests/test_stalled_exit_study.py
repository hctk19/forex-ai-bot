from datetime import timedelta
import sqlite3

from market_analyst.exit_trials import STALL_POLICY, loss_paths, report
from test_observed_costs_and_matched_exits import NOW, Candle, candidate, open_trade


def test_six_closed_bars_tighten_only_the_stall_arm(tmp_path):
    path=tmp_path/'paper.db'
    journal=open_trade(path,candidate())
    bars=[Candle(NOW+timedelta(minutes=5*i),99.7,100.1,99.65,99.7) for i in range(6)]
    journal.observe('EUR/USD',bars,NOW+timedelta(minutes=30))
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT stop FROM v3_exit_trials WHERE policy=?",(STALL_POLICY,)).fetchone()==(99.5,)
        assert db.execute("SELECT stop FROM v3_paper_trades").fetchone()==(99,)
    next_bar=Candle(NOW+timedelta(minutes=30),99.7,99.8,98.9,99.1)
    journal.observe('EUR/USD',bars+[next_bar],NOW+timedelta(minutes=35))
    with sqlite3.connect(path) as db:
        outcome=report(db)['stall_comparison']
        assert outcome['matched']==1
        assert outcome['mean_delta_r']==.5


def test_loss_categories_keep_unmeasured_outcomes_separate():
    with sqlite3.connect(':memory:') as db:
        db.execute("CREATE TABLE v3_paper_trades(status,net_r,mfe_r,excursion_bars)")
        db.executemany("INSERT INTO v3_paper_trades VALUES(?,?,?,?)",[
            ('CLOSED',-1,.004,12),('CLOSED',-1,1.2,5),('CLOSED',-1,None,0),
            ('CLOSED',-1,.6,3),('AMBIGUOUS',-1,1.2,5),('CLOSED',1,2,5)])
        assert {k:v['count'] for k,v in loss_paths(db).items()}=={
            'STALLED_BELOW_025R':1,'GAVE_BACK_1R':1,'UNKNOWN_PATH':1,'BETWEEN_025R_AND_1R':1}
