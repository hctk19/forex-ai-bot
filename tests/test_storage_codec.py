import base64
import json
import sqlite3
import zlib
from contextlib import closing
from datetime import UTC, datetime

import pytest

from market_analyst import storage_codec as codec
from market_analyst.storage_maintenance import prune_database, compact_database


def test_large_unicode_evidence_roundtrip_and_legacy_compatibility():
    evidence={'symbol':'XAU/USD','notes':['Türkçe kanıt ✓'*50]*300,'entry':{'price':4012.12345,'approved':False}}
    packed=codec.dumps(evidence,ensure_ascii=False)
    assert len(packed)<len(json.dumps(evidence))/5
    assert codec.loads(packed)==evidence
    assert codec.loads(json.dumps(evidence))==evidence
    assert codec.compact(packed)==packed
    assert codec.loads(codec.dumps({'small':True}))=={'small':True}


@pytest.mark.parametrize('changes',[
    {'bytes':True}, {'bytes':codec.MAX_JSON_BYTES+1}, {'bytes':1},
    {'data':'invalid!'}, {'data':base64.b64encode(zlib.compress(b'{}')+b'extra').decode()},
])
def test_corrupt_or_unbounded_envelope_rejected(changes):
    envelope=json.loads(codec.dumps({'notes':'evidence'*3000}))
    envelope.update(changes)
    with pytest.raises(json.JSONDecodeError):codec.loads(json.dumps(envelope))


def test_historical_signal_analysis_compressed_losslessly_and_database_shrinks(tmp_path):
    path=tmp_path/'market_analyst.db'
    now=datetime.now(UTC)
    evidence={'notes':['full historical signal evidence'*100]*300,'decision':'BUY'}
    raw=json.dumps(evidence)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE analyses(id TEXT,created_at TEXT,decision TEXT,telegram_sent INTEGER,telegram_attempted INTEGER,payload TEXT)')
        db.executemany('INSERT INTO analyses VALUES(?,?,?,?,?,?)',[(str(i),now.isoformat(),'BUY',1,1,raw) for i in range(20)])
    before=path.stat().st_size
    prune_database(path,now)
    assert compact_database(path)>before*.8
    with closing(sqlite3.connect(path)) as db:
        rows=db.execute('SELECT id,payload FROM analyses').fetchall()
        assert len(rows)==20
        assert all(codec.loads(row[1])==evidence for row in rows)
        assert db.execute('PRAGMA quick_check').fetchone()==('ok',)


def test_compressed_scan_and_team_evidence_remain_readable_in_telegram(tmp_path):
    from market_analyst.agents.runtime import PaperJournal
    from market_analyst.telegram_status import status_text
    from market_analyst.evidence_reports import team_report
    path=tmp_path/'main.db'
    PaperJournal(path,team_lab=False)
    now=datetime.now(UTC)
    scan={'assets':{'XAU/USD':{'decision':'BUY','confidence':72,'final_decision':'WAIT',
        'blockers':['GROUP_NET_RR_THRESHOLD'],'group_policy':{'net_rr':1.4,'minimum_rr':1.7},
        'strategy_evidence':{'notes':'full evidence '*2000}}}}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('INSERT INTO v3_market_group_scans(at,payload) VALUES(?,?)',(now.isoformat(),codec.dumps(scan)))
    output=status_text(path,'/adaylar',now=now)
    assert 'XAU/USD' in output and 'okunamiyor' not in output
    review={'decision':'WAIT','notes':'complete evidence '*2000,'collaboration':{'rounds':[{'messages':[
        {'sender':'execution','recipient':'strategy','issue':'COST_NOT_VERIFIED','action':{'sample':12}}]}]}}
    text='\n'.join(team_report({'at':now.isoformat(),'symbol':'XAU/USD','review_json':codec.dumps(review)}))
    assert 'COST_NOT_VERIFIED' in text and '12' in text


def test_large_historical_ai_reviews_are_preserved_losslessly(tmp_path):
    path=tmp_path/'market_analyst.db'
    now=datetime.now(UTC)
    review={'candidate':{'asset':'EUR/USD','decision':'BUY','candles':['full evidence'*200]*300},
            'review':{'verdict':'APPROVE','confidence':72}}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute('CREATE TABLE trade_ai_reviews(id TEXT PRIMARY KEY, analysis_id TEXT, payload TEXT)')
        db.executemany('INSERT INTO trade_ai_reviews VALUES(?,?,?)',
                       [(str(i),'protected-analysis',json.dumps(review)) for i in range(20)])
    before=path.stat().st_size
    prune_database(path,now)
    assert compact_database(path)>before*.8
    with closing(sqlite3.connect(path)) as db:
        rows=db.execute('SELECT analysis_id,payload FROM trade_ai_reviews').fetchall()
        assert len(rows)==20
        assert all(link=='protected-analysis' and codec.loads(raw)==review for link,raw in rows)
