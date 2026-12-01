"""A recovered remote connection must not hide newer persistent fallback bars."""
import sqlite3
import unittest
from contextlib import contextmanager,closing
from datetime import UTC,datetime,timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
from unittest.mock import patch
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.models import Candle,Timeframe

class Remote:
    def __init__(self,rows):self.rows=rows;self.statements=[]
    def execute(self,sql,params=()):
        self.statements.append(sql)
        return NS(fetchall=lambda:self.rows)
    def commit(self):pass

@contextmanager
def connection(remote):yield remote

def remote_row(stamp,close,updated):
    return ('NAS100','5m',stamp,100.,110.,90.,close,'IG_STREAM',True,updated,updated)

class CanonicalRecovery(unittest.TestCase):
    def seed(self,path):
        with patch.dict('os.environ',{'COMMODITY_STORE_BACKEND':'sqlite'}):
            store=CommodityCandleStore(database_url='',sqlite_path=path)
            at=datetime.now(UTC).replace(second=0,microsecond=0)-timedelta(minutes=10)
            store.upsert('NAS100',Timeframe.M5,(Candle(at,100,110,90,105),),source='IG_STREAM')
        return at

    def test_remote_recovery_preserves_local_and_imports_missing_new_tail(self):
        with TemporaryDirectory() as tmp,patch.dict('os.environ',{'V2_PERSISTENT_STORAGE':'true','COMMODITY_STORE_BACKEND':'auto'}):
            path=Path(tmp)/'candles.sqlite3';at=self.seed(path)
            remote=Remote([remote_row(at,91,datetime.now(UTC)-timedelta(days=1)),
                           remote_row(at+timedelta(minutes=5),107,datetime.now(UTC))])
            store=CommodityCandleStore(database_url='private-not-logged',sqlite_path=path)
            with patch.object(store,'_postgres_connection',side_effect=lambda:connection(remote)):
                self.assertEqual(store.backend,'sqlite')
                data=store.completed_candles('NAS100',Timeframe.M5,10)
                self.assertEqual([b.close for b in data],[105,107])
                # A later read stays local and does not reconnect/reselect.
                store.completed_candles('NAS100',Timeframe.M5,10)
                self.assertEqual(len(remote.statements),1)
            self.assertTrue(remote.statements[0].startswith('SELECT'))
            self.assertIn('tail_rank<=300',remote.statements[0])
            backup=path.with_name('candles.before_backend_reconcile.sqlite3')
            with closing(sqlite3.connect(backup)) as db:
                self.assertEqual(db.execute('SELECT close FROM commodity_candles').fetchall(),[(105.,)])
                self.assertEqual(db.execute('PRAGMA quick_check').fetchone()[0],'ok')

    def test_newer_remote_revision_wins_without_deleting_unrelated_local_bars(self):
        with TemporaryDirectory() as tmp,patch.dict('os.environ',{'V2_PERSISTENT_STORAGE':'true','COMMODITY_STORE_BACKEND':'auto'}):
            path=Path(tmp)/'candles.sqlite3';at=self.seed(path)
            remote=Remote([remote_row(at,108,datetime.now(UTC)+timedelta(seconds=1))])
            store=CommodityCandleStore(database_url='private',sqlite_path=path)
            with patch.object(store,'_postgres_connection',side_effect=lambda:connection(remote)):
                self.assertEqual(store.completed_candles('NAS100',Timeframe.M5,10)[0].close,108)

    def test_remote_outage_does_not_hide_or_erase_existing_local_history(self):
        with TemporaryDirectory() as tmp,patch.dict('os.environ',{'V2_PERSISTENT_STORAGE':'true','COMMODITY_STORE_BACKEND':'auto'}):
            path=Path(tmp)/'candles.sqlite3';self.seed(path)
            store=CommodityCandleStore(database_url='private-secret',sqlite_path=path)
            with patch.object(store,'_postgres_connection',side_effect=RuntimeError('private-secret')):
                with self.assertLogs('market_analyst.commodity_store',level='WARNING') as logs:
                    self.assertEqual(store.completed_candles('NAS100',Timeframe.M5,10)[0].close,105)
                self.assertNotIn('private-secret',' '.join(logs.output))

    def test_empty_or_absent_local_history_does_not_override_remote_preference(self):
        with TemporaryDirectory() as tmp,patch.dict('os.environ',{'V2_PERSISTENT_STORAGE':'true','COMMODITY_STORE_BACKEND':'auto'}):
            store=CommodityCandleStore(database_url='private',sqlite_path=Path(tmp)/'new.sqlite3')
            remote=Remote([])
            with patch.object(store,'_postgres_connection',side_effect=lambda:connection(remote)):
                self.assertEqual(store.backend,'postgres')

    def test_explicit_postgres_preference_is_preserved(self):
        with TemporaryDirectory() as tmp,patch.dict('os.environ',{'V2_PERSISTENT_STORAGE':'true','COMMODITY_STORE_BACKEND':'postgres'}):
            path=Path(tmp)/'candles.sqlite3';self.seed(path)
            store=CommodityCandleStore(database_url='private',sqlite_path=path)
            with patch.object(store,'_postgres_connection',side_effect=lambda:connection(Remote([]))):
                self.assertEqual(store.backend,'postgres')

    def test_unverified_local_file_is_not_pinned(self):
        with TemporaryDirectory() as tmp,patch.dict('os.environ',{'V2_PERSISTENT_STORAGE':'true','COMMODITY_STORE_BACKEND':'auto'}):
            path=Path(tmp)/'candles.sqlite3';path.write_bytes(b'not a database')
            store=CommodityCandleStore(database_url='private',sqlite_path=path)
            with patch.object(store,'_postgres_connection',side_effect=lambda:connection(Remote([]))):
                self.assertEqual(store.backend,'postgres')

if __name__=='__main__':unittest.main()
