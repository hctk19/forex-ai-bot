"""Offline regressions using the production analysis and quote contracts."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from market_analyst.agents.core import Candidate
from market_analyst.agents.shadow import observe_analysis
from market_analyst.agents.supervisor import review_candidate
from market_analyst.decision import ExecutionQuality
from market_analyst.models import Decision, MarketRegime, TradeIdea
from market_analyst.multi_timeframe import TrendDirection


class ShadowTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 15, 15, tzinfo=UTC)
        self.analysis = SimpleNamespace(
            asset="EUR/USD", decision=Decision.BUY, regime=MarketRegime.STRONG_TREND,
            trade_idea=TradeIdea(1.099, 1.101, 1.095, (1.112,), "paper",
                                 reference_price=1.1002, setup_atr=0.002),
            review_context={"timeframe_trends": {"1h": {"direction": TrendDirection.BULLISH}}},
        )
        self.quote = ExecutionQuality(90, True, True, bid=1.1, ask=1.1002,
                                      quote_timestamp=self.now - timedelta(seconds=2))

    def test_maps_production_regime_trend_reference_and_atr(self):
        with patch("market_analyst.agents.shadow.review_candidate", wraps=review_candidate) as review:
            result = observe_analysis(self.analysis, self.quote, now=self.now)
        candidate = review.call_args.args[0]
        self.assertEqual(candidate.regime, "strong_trend")
        self.assertEqual(candidate.trend, "bullish")
        self.assertEqual(candidate.entry, 1.1002)
        self.assertEqual(candidate.atr, 0.002)
        self.assertEqual(candidate.quote_age_seconds, 2)
        self.assertEqual(result["decision"], "WAIT")
        self.assertIn("NEWS_STATUS_UNVERIFIED", result["blockers"])
        self.assertIn("POSITION_SIZING_INPUT_UNAVAILABLE", result["blockers"])
        self.assertNotIn("UNSUPPORTED_OR_UNCONFIRMED_REGIME", result["blockers"])
        self.assertFalse(result["live_trading_allowed"])
        self.assertFalse(result["telegram_live_signal_allowed"])

    def test_unknown_quote_timestamp_is_stale(self):
        result = observe_analysis(self.analysis, replace(self.quote, quote_timestamp=None), now=self.now)
        self.assertIn("STALE_QUOTE", result["blockers"])

    def test_future_quote_is_invalid(self):
        quote = replace(self.quote, quote_timestamp=self.now + timedelta(seconds=5))
        self.assertIn("INVALID_OR_MISSING_MARKET_DATA",
                      observe_analysis(self.analysis, quote, now=self.now)["blockers"])

    def test_naive_timestamp_is_unverified(self):
        quote = SimpleNamespace(bid=1.1, ask=1.1002, quote_timestamp=self.now.replace(tzinfo=None))
        self.assertIn("STALE_QUOTE", observe_analysis(self.analysis, quote, now=self.now)["blockers"])

    def test_no_trade_has_no_fabricated_agent_approval(self):
        self.analysis.decision = Decision.NO_TRADE
        self.analysis.trade_idea = None
        with patch("market_analyst.agents.shadow.review_candidate") as review:
            self.assertIsNone(observe_analysis(self.analysis, self.quote, now=self.now))
        review.assert_not_called()

    def test_sell_uses_bearish_evidence(self):
        self.analysis.decision = Decision.SELL
        self.analysis.trade_idea = TradeIdea(1.099, 1.101, 1.105, (1.088,), "paper", setup_atr=0.002)
        self.analysis.review_context["timeframe_trends"]["1h"]["direction"] = "bearish"
        result = observe_analysis(self.analysis, self.quote, now=self.now)
        self.assertNotIn("TREND_NOT_ALIGNED", result["blockers"])

    def test_emits_all_seven_agent_findings(self):
        with self.assertLogs("market_analyst.agents", level="INFO") as logs:
            result = observe_analysis(self.analysis, self.quote, now=self.now)
        self.assertEqual(len(result["findings"]), 7)
        self.assertTrue(any("V3_SHADOW_DECISIONS" in line for line in logs.output))

    def test_analysis_is_not_mutated(self):
        before = repr(self.analysis)
        observe_analysis(self.analysis, self.quote, now=self.now)
        self.assertEqual(repr(self.analysis), before)

    def test_malformed_candidate_fails_closed(self):
        candidate = Candidate("EURUSD", "BUY", None, 1.095, 1.112, 1.1, 1.1002, regime=None)
        result = review_candidate(candidate)
        self.assertEqual(result["decision"], "WAIT")
        self.assertEqual(len(result["findings"]), 7)
        self.assertFalse(result["live_trading_allowed"])

    def test_observer_runs_after_http_quote_refresh(self):
        source = (Path(__file__).resolve().parents[1] / "market_analyst" / "app.py").read_text(encoding="utf-8")
        self.assertLess(source.index("provider.execution_quality(snapshot, allow_http=True)"),
                        source.index("observe_analysis(analysis, execution, now=now)"))
