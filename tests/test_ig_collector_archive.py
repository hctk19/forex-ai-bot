import sqlite3
import tempfile
import unittest
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.ig_collector import collect
from market_analyst.models import Timeframe


class CollectorTests(unittest.TestCase):
    def test_requires_demo_and_shared_storage(self):
        for environment, backend in (("LIVE", "postgres"), ("DEMO", "sqlite")):
            provider = Mock(environment=environment, configured=True)
            provider.candle_store.backend = backend
            with self.assertRaises(RuntimeError):
                collect(provider, Mock())
            provider.stream.start.assert_not_called()

    def test_stops_stream_on_shutdown(self):
        provider = Mock(environment="DEMO", configured=True)
        provider.candle_store.backend = "postgres"
        stop = Mock()
        collect(provider, stop)
        stop.wait.assert_called_once()
        provider.shutdown.assert_called_once()

    def test_archive_restores_only_closed_stream_bars_once(self):
        stamp = datetime(2020, 12, 2, 7, 20, tzinfo=UTC)
        with tempfile.TemporaryDirectory() as tmp, sqlite3.connect(":memory:") as remote:
            store = CommodityCandleStore(database_url="", sqlite_path=Path(tmp) / "candles.db")
            self.assertEqual(store.backend, "sqlite")
            store.database_url = "test"
            store._create_schema(remote, postgres=False)
            for offset, source, done in ((0, "IG_STREAM", 1), (5, "IG_REST", 1),
                                         (10, "IG_STREAM", 0), (15, "IG_STREAM", 1)):
                ts = str(stamp + timedelta(minutes=offset))
                remote.execute("INSERT INTO commodity_candles VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                               ("XAU/USD", Timeframe.M5.value, ts, 10, 12, 9, 11, source, done, ts, ts))
            bad = str(stamp + timedelta(minutes=5))
            remote.execute("INSERT INTO commodity_candles VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           ("XAU/USD", Timeframe.M5.value, bad, 10, 8, 9, 11, "IG_STREAM", 1, bad, bad))
            with patch.object(store, "_postgres_connection", return_value=nullcontext(remote)):
                end = stamp + timedelta(minutes=10)
                self.assertEqual(store.restore_stream_window("XAU/USD", stamp, end), 1)
                self.assertEqual(store.restore_stream_window("XAU/USD", stamp, end), 0)
            self.assertEqual(store.latest("XAU/USD", Timeframe.M5).timestamp, stamp)
