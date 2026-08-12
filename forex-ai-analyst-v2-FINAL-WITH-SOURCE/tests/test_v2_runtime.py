from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from market_analyst.cooldown import PersistentCooldown
from market_analyst.decision import ExecutionQuality, decide
from market_analyst.market_data import TwelveDataV2Provider
from market_analyst.models import Timeframe, Decision
from market_analyst.news_macro import (
    AssetImpact, Direction, IntradayMarketState, NewsMacroContext,
)
from test_market_analyst_models import _aligned_trend, _bullish_structure, _candles
from market_analyst.context import ContextAssessment
from market_analyst.market_regime import RegimeAssessment
from market_analyst.models import MarketRegime


class V2RuntimeIntegrationTests(unittest.TestCase):
    def test_higher_timeframe_provider_cache_is_used(self):
        provider = TwelveDataV2Provider("key")
        calls = []
        rows = [{"datetime": f"2026-08-{day:02d}", "open": "10", "high": "11", "low": "9", "close": "10"} for day in range(1, 4)]
        provider._get = lambda endpoint, params: calls.append(endpoint) or {"values": list(reversed(rows))}
        provider.get_completed_candles("EUR/USD", Timeframe.DAILY, 2)
        provider.get_completed_candles("EUR/USD", Timeframe.DAILY, 2)
        self.assertEqual(["time_series"], calls)

    def test_persistent_cooldown_survives_new_instance(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.db"
            first = PersistentCooldown(path, 60)
            first.mark_sent("EUR/USD", "BUY", now=datetime(2026, 8, 12, tzinfo=UTC))
            second = PersistentCooldown(path, 60)
            self.assertFalse(second.allows("EUR/USD", "BUY", now=datetime(2026, 8, 12, 0, 30, tzinfo=UTC)))
            self.assertTrue(second.allows("EUR/USD", "SELL", now=datetime(2026, 8, 12, 0, 30, tzinfo=UTC)))

    def test_conflicting_news_macro_changes_buy_to_wait(self):
        now = datetime(2026, 8, 12, tzinfo=UTC)
        context = NewsMacroContext(
            "XAU/USD", True, (AssetImpact("XAU/USD", Direction.BEARISH, 80, "bearish evidence"),),
            (), (), (), IntradayMarketState("XAU/USD", 0, Direction.NEUTRAL, False, False, now, "test"),
            "Net bearish semantic evidence.", (),
        )
        result = decide(
            symbol="XAU/USD", created_at=now, price=110, trend=_aligned_trend(), structure=_bullish_structure(),
            regime=RegimeAssessment(MarketRegime.STRONG_TREND, 90, ()),
            context=ContextAssessment(10, 50, (), (), (), ()), execution=ExecutionQuality(90, True, True), news_macro=context,
        )
        self.assertEqual(Decision.WAIT, result.decision)


if __name__ == "__main__":
    unittest.main()
