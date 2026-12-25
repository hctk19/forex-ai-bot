import sqlite3
import pytest
from market_analyst.agents.runtime import PaperJournal


def test_reconstruction():
    db=sqlite3.connect(':memory:')
    db.execute("""CREATE TABLE v3_paper_trades(id,symbol,side,opened_at,closed_at,entry,
        original_stop,tp1,tp2,partial,friction,net_r,status)""")
    db.executemany("INSERT INTO v3_paper_trades VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",[
        (1,'A','BUY','1','3',100,98,104,108,1,.5,5.5/2.5,'CLOSED'),
        (2,'B','SELL','1','2',100,102,96,None,0,.5,-3.5/2.5,'CLOSED'),
        (3,'C','SELL','1','4',100,102,96,None,0,0,1,'AMBIGUOUS'),
        (4,'D','BUY','1','5',100,98,104,None,0,0,None,'OPEN')])
    db.execute('PRAGMA query_only=on')
    a,b=PaperJournal.closed_price_report(db)
    assert a['id']==1 and a['model_average_exit']==106 and a['model_last_exit']==108
    assert a['model_net_points']==pytest.approx(5.5)
    assert b['id']==2 and b['model_last_exit']==103
