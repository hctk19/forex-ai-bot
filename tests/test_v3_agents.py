"""Offline smoke tests: python -m unittest discover -s tests -p test_v3_agents.py"""
import unittest
from market_analyst.agents.core import Candidate
from market_analyst.agents import review_candidate

def sample(**overrides):
    data = dict(symbol="EURUSD", side="BUY", entry=1.1000, stop=1.0950,
                target=1.1110, bid=1.0999, ask=1.1001, regime="strong_trend",
                trend="bullish", news_status="verified_clear", equity=1000,
                contract_value_per_price_unit=100000, atr=0.002)
    data.update(overrides)
    return Candidate(**data)

class AgentTests(unittest.TestCase):
    def test_paper_candidate_never_live(self):
        result = review_candidate(sample())
        self.assertEqual(result["decision"], "PAPER_CANDIDATE")
        self.assertFalse(result["live_trading_allowed"])
        self.assertFalse(result["telegram_live_signal_allowed"])
        self.assertEqual(len(result["findings"]), 7)

    def test_news_unknown_blocks(self):
        self.assertIn("NEWS_STATUS_UNVERIFIED", review_candidate(sample(news_status="unknown"))["blockers"])

    def test_wrong_stop_blocks(self):
        self.assertIn("INVALID_BUY_LEVEL_ORDER", review_candidate(sample(stop=1.105))["blockers"])

    def test_spread_blocks(self):
        self.assertIn("SPREAD_TOO_LARGE_RELATIVE_TO_STOP", review_candidate(sample(bid=1.098, ask=1.1001))["blockers"])

    def test_low_reward_blocks(self):
        self.assertIn("NET_RR_BELOW_THRESHOLD", review_candidate(sample(target=1.102))["blockers"])

    def test_stale_quote_blocks(self):
        self.assertIn("STALE_QUOTE", review_candidate(sample(quote_age_seconds=60))["blockers"])

    def test_unverified_regime_blocks(self):
        self.assertIn("UNSUPPORTED_OR_UNCONFIRMED_REGIME", review_candidate(sample(regime="unknown"))["blockers"])

if __name__ == "__main__":
    unittest.main()
