from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import pandas as pd

from market_analyst.models import Candle, Timeframe
from market_analyst.yfinance_provider import YFinanceProvider


class YahooMinuteRepairTests(TestCase):
    def test_only_exact_same_feed_buckets_and_one_request(self):
        end = datetime.now(UTC).replace(second=0, microsecond=0)
        end -= timedelta(minutes=end.minute % 15 + 15)
        first = end - timedelta(minutes=30)
        base = (Candle(first, 11, 12, 10, 11), Candle(end, 11, 12, 10, 11))
        stamps = pd.date_range(first, periods=30, freq="min")
        frame = pd.DataFrame(dict(Open=11., High=12., Low=10., Close=11.5), index=stamps)
        with TemporaryDirectory() as tmp, patch("market_analyst.yfinance_provider.datetime", wraps=datetime) as clock:
            clock.now.return_value = end + timedelta(minutes=15, seconds=1)
            p = YFinanceProvider(cache_path=Path(tmp) / "cache.db")
            with patch.object(p, "_download", return_value=frame) as fetch:
                result = p._restore_fx_interior("USD/SEK", Timeframe.M15, base, 10)
                self.assertEqual([b.timestamp for b in result], [first, first + timedelta(minutes=15), end])
                self.assertEqual(result[1].close, 11.5)
                self.assertEqual((result[0], result[-1]), base)
                self.assertEqual(p._restore_fx_interior("USD/SEK", Timeframe.M15, base, 10), result)
                fetch.assert_called_once_with("SEK=X", "1m", "1d")
            for bad in (frame.drop(stamps[-1]), pd.concat([frame, frame.iloc[[-1]]])):
                p._fx_minute_cache.clear()
                with patch.object(p, "_download", return_value=bad):
                    self.assertEqual(p._restore_fx_interior("USD/SEK", Timeframe.M15, base, 10), base)
