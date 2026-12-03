from dataclasses import replace
import unittest
from unittest.mock import patch

from market_analyst.instrument_strategies import propose
from market_analyst.models import Timeframe
from test_instrument_v1 import NOW, snapshot


class EnergyRetest(unittest.TestCase):
    def test_closed_retest_and_distant_target_in_both_directions(self):
        for side in ("BUY", "SELL"):
            with self.subTest(side=side):
                data = snapshot("WTI")
                series = dict(data.series)
                bars = list(series[Timeframe.M5].candles)
                bars[-2] = replace(bars[-2], open=100.5, high=100.85, low=100.3, close=100.75)
                bars[-1] = replace(bars[-1], open=100.65, high=101.16, low=100.60, close=101.10)
                series[Timeframe.M5] = replace(series[Timeframe.M5], candles=bars)
                if side == "SELL":
                    for tf, item in series.items():
                        reflected = [replace(b, open=200-b.open, high=200-b.low,
                                             low=200-b.high, close=200-b.close) for b in item.candles]
                        series[tf] = replace(item, candles=reflected)
                wall = 120 if side == "BUY" else 80
                with patch("market_analyst.instrument_strategies.opposing_targets", return_value=[wall]):
                    result = propose(replace(data, series=series), now=NOW)
                self.assertTrue(result["accepted"], result)
                self.assertEqual(result["side"], side)
                self.assertEqual(result["evidence"]["retest_candle_at"], bars[-1].timestamp.isoformat())
                self.assertEqual(result["target2"], wall)
                self.assertLess(abs(result["target"]-result["entry"]), abs(wall-result["entry"]))
                self.assertGreaterEqual(result["evidence"]["net_rr"], result["evidence"]["minimum_rr"])
