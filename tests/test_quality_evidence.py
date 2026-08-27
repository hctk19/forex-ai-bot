from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch
import unittest

from market_analyst.assets import get_asset_profile, list_asset_profiles
from market_analyst.context import ContextAssessment
from market_analyst.contextual_evidence import assess_session
from market_analyst.decision import ExecutionQuality, SpreadState
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.market_structure import analyze_market_structure
from market_analyst.memory import AnalysisMemory
from market_analyst.models import Candle, Decision, Timeframe
from market_analyst.price_action import analyze_price_action
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.technical_evidence import EvidenceDirection, analyze_technical
from market_analyst.volatility import analyze_volatility
from market_analyst.analyst import analyze_market


class TechnicalEvidenceTests(unittest.TestCase):
    def test_all_required_indicators_are_calculated(self):
        result = analyze_technical(_trend_candles(240, .15))
        names = {item.name for item in result.indicators}
        self.assertTrue({"EMA20", "EMA50", "EMA200", "RSI14", "MACD", "Bollinger20x2", "ATR14", "ADX14", "Momentum10"}.issubset(names))
        self.assertGreater(result.quality_score, 0)
        self.assertEqual(EvidenceDirection.BULLISH, result.dominant_direction)


class PriceActionEvidenceTests(unittest.TestCase):
    def test_bos_displacement_fvg_and_premium_discount(self):
        candles = list(_wave_candles())
        prior_high = max(item.high for item in candles[-21:-1])
        latest = Candle(candles[-1].timestamp + timedelta(hours=1), prior_high + 1, prior_high + 5, prior_high + .8, prior_high + 4.5)
        candles.append(latest)
        structure = analyze_market_structure(candles, Timeframe.H1)
        result = analyze_price_action(candles, structure, atr=1.0)
        kinds = {item.kind for item in result.signals}
        self.assertIn("BOS", kinds)
        self.assertIn("displacement", kinds)
        self.assertIn(result.premium_discount, {"premium", "discount"})

    def test_false_breakout_liquidity_sweep_and_choch(self):
        candles = list(_wave_candles())
        structure = analyze_market_structure(candles, Timeframe.H1)
        prior_high = max(item.high for item in candles[-21:-1])
        candles.append(Candle(candles[-1].timestamp + timedelta(hours=1), prior_high - 1, prior_high + 2, prior_high - 2, prior_high - .5))
        result = analyze_price_action(candles, structure, atr=1.0)
        self.assertTrue({"false_breakout", "liquidity_sweep"}.intersection(item.kind for item in result.signals))


class VolatilityEvidenceTests(unittest.TestCase):
    def test_compression_expansion_and_abnormal_anomaly(self):
        compressed = _range_candles([2] * 55 + [.4] * 5)
        expanded = _range_candles([1] * 55 + [3] * 5)
        anomaly_rows = list(_range_candles([1] * 60))
        last = anomaly_rows[-1]
        anomaly_rows[-1] = Candle(last.timestamp, 100, 110, 90, 100.2)
        self.assertTrue(analyze_volatility(compressed).compression)
        self.assertTrue(analyze_volatility(expanded).expansion)
        self.assertTrue(analyze_volatility(anomaly_rows, sensitive_asset=True).data_anomaly)


class RuntimeEvidenceIntegrationTests(unittest.TestCase):
    def test_runtime_analysis_includes_new_confidence_dimensions(self):
        candles = _trend_candles(240, .12)
        data = MultiTimeframeData("EUR/USD", {tf: CandleSeries("EUR/USD", tf, candles, "test", datetime.now(UTC)) for tf in (Timeframe.DAILY, Timeframe.H4, Timeframe.H1)}, datetime.now(UTC))
        result = analyze_market(data, created_at=datetime.now(UTC), execution=ExecutionQuality(65, None, True, ("Live broker spread must be checked manually.",)))
        confidence = result.confidence_breakdown.as_dict()
        self.assertTrue({"technical", "structure", "volatility", "correlation", "session", "execution"}.issubset(confidence))
        self.assertTrue(any("spread" in item.summary.lower() for item in result.reasons_against))

    def test_unknown_spread_is_not_fake_acceptable(self):
        quality = ExecutionQuality(65, None, True)
        self.assertEqual(SpreadState.UNKNOWN, quality.spread_state)
        self.assertIsNone(quality.spread_is_acceptable)

    def test_all_48_assets_are_evaluated(self):
        provider = MagicMock()
        provider.scan_metrics.return_value = {"http_requests": 0, "cache_hits": 0, "cache_misses": 0, "429_count": 0, "yfinance_downloads": 0, "yfinance_cache_hits": 0, "yfinance_cache_misses": 0}
        provider.budget_snapshot.return_value = MagicMock(used_operational=0, operational_budget=650, operational_remaining=650, used_today=0, remaining_today=800)
        visited = []
        def unavailable(symbol, provider, **kwargs):
            visited.append(symbol)
            from market_analyst.market_data import MarketDataUnavailable
            raise MarketDataUnavailable("test")
        from market_analyst.app import scan_once
        with patch("market_analyst.app.build_provider_snapshot", side_effect=unavailable):
            counts = scan_once(provider=provider, articles=(), calendar=(), observations=())
        self.assertEqual(48, len(visited))
        self.assertEqual(48, counts["DATA_UNAVAILABLE"])


class ProviderAndMemoryQualityTests(unittest.TestCase):
    def test_macro_routes_to_yfinance(self):
        twelve, yahoo = MagicMock(), MagicMock()
        router = HybridMarketDataProvider(twelve, yahoo)
        for symbol in ("DXY", "US10Y", "VIX"):
            self.assertIs(yahoo, router.provider_for(symbol))

    def test_active_universe_replaces_crypto_with_scandinavian_fx(self):
        symbols = {profile.symbol for profile in list_asset_profiles()}
        self.assertNotIn("BTC/USD", symbols)
        self.assertNotIn("ETH/USD", symbols)
        self.assertIn("EUR/NOK", symbols)
        self.assertIn("GBP/SEK", symbols)
        self.assertEqual(48, len(symbols))

    def test_signal_outcome_snapshot_persists(self):
        from market_analyst.models import ConfidenceBreakdown, MarketAnalysis, MarketRegime, TradeIdea
        with TemporaryDirectory() as directory:
            memory = AnalysisMemory(Path(directory) / "memory.db")
            analysis = MarketAnalysis("XAU/USD", datetime.now(UTC), Decision.BUY, 80, MarketRegime.STRONG_TREND, ConfidenceBreakdown(80,70,70,70,80,60), "test", trade_idea=TradeIdea(100,101,98,(103,105),"test"))
            analysis_id = memory.record(analysis)
            memory.record_signal_snapshot(analysis_id, "4h", price=105, max_favorable_excursion=5, max_adverse_excursion=1, tp1_hit=True, tp2_hit=True, sl_hit=False, outcome="WIN")
            stats = memory.confluence_statistics("XAU/USD", "strong_trend")
        self.assertEqual(1, stats["sample_size"])
        self.assertEqual(100.0, stats["tp1_hit_rate"])


def _trend_candles(count, increment):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return tuple(Candle(start + timedelta(hours=i), 100 + increment*i, 101 + increment*i, 99 + increment*i, 100.6 + increment*i) for i in range(count))


def _wave_candles():
    start = datetime(2026, 1, 1, tzinfo=UTC)
    rows = []
    for i in range(35):
        open_price, close = 100 + i*.1, 100.5 + i*.1
        rows.append(Candle(start + timedelta(hours=i), open_price, max(open_price, close) + 1 + (i % 5)*.2, min(open_price, close) - 1 - (i % 3)*.2, close))
    return tuple(rows)


def _range_candles(ranges):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return tuple(Candle(start + timedelta(hours=i), 100, 100 + value/2, 100 - value/2, 100) for i, value in enumerate(ranges))
