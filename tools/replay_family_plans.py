"""Read-only replay of captured family_v2 or instrument_v1 entry plans, never future trade outcomes."""
import argparse
from contextlib import closing
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
from market_analyst.family_strategies import propose
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.models import Candle, Timeframe

def replay(path, *, limit=100):
    if type(limit) is not int or not 1 <= limit <= 10000:
        raise ValueError('Replay limit must be between 1 and 10000')
    report=dict(verified=0,mismatched=0,skipped=0,details=[],
                read_only=True,profitability_verified=False)
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
        db.row_factory=sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        rows=db.execute("SELECT id,symbol,side,opened_at,original_stop,tp1,review_json FROM v3_paper_trades ORDER BY id DESC LIMIT ?",(limit,)).fetchall()
        for row in rows:
            review=json.loads(row['review_json'])
            if not review.get('strategy_id','').startswith(('family_v2_','instrument_v1_')):
                report['skipped']+=1
                continue
            audit=review.get('entry_audit',{})
            history=audit.get('strategy_history')
            if not history:
                report['skipped']+=1
                report['details'].append(dict(id=row['id'],reason='CAPTURED_HISTORY_UNAVAILABLE'))
                continue
            digest=hashlib.sha256(json.dumps(history,sort_keys=True,allow_nan=False).encode()).hexdigest()
            if digest!=audit.get('strategy_input_sha256'):
                report['mismatched']+=1
                report['details'].append(dict(id=row['id'],reason='INPUT_DIGEST_MISMATCH'))
                continue
            now=datetime.fromisoformat(row['opened_at'])
            series={}
            for key,values in history.items():
                tf=Timeframe(key)
                bars=[Candle(datetime.fromisoformat(b['at']),b['open'],b['high'],b['low'],b['close']) for b in values]
                series[tf]=CandleSeries(row['symbol'],tf,bars,audit.get('providers',{}).get(key,'captured'),now)
            planner=propose
            if review['strategy_id'].startswith('instrument_v1_'):
                from market_analyst.instrument_strategies import propose as planner
                from market_analyst.instrument_profiles import get_profile
                if review.get('strategy_evidence',{}).get('profile_fingerprint')!=get_profile(row['symbol']).fingerprint:
                    report['skipped']+=1
                    report['details'].append(dict(id=row['id'],reason='PROFILE_VERSION_CHANGED'))
                    continue
            proposal=planner(MultiTimeframeData(row['symbol'],series,now),now=now)
            matched=(proposal['accepted'] and proposal['strategy_id']==review['strategy_id']
                     and proposal['side']==row['side']
                     and proposal['entry']==audit.get('planned_entry')
                     and proposal['stop']==row['original_stop'] and proposal['target']==row['tp1'])
            report['verified' if matched else 'mismatched']+=1
            if not matched:
                report['details'].append(dict(id=row['id'],reason=proposal['reason']))
    return report

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database',type=Path)
    parser.add_argument('--limit',type=int,default=100)
    args=parser.parse_args()
    print(json.dumps(replay(args.database,limit=args.limit),indent=2,allow_nan=False))

if __name__=='__main__':
    main()
