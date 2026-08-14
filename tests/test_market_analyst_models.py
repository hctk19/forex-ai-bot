from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from market_analyst.models import (
    ConfidenceBreakdown,
    Decision,
    MarketAnalysis,
    MarketRegime,
    TradeIdea,
)
from market_analyst.assets import AssetClass, get_asset_profile, list_asset_profiles
from market_analyst.market_data import CandleSeries, MarketDataError, MultiTimeframeData, normalize_candles
from market_analyst.models import Candle, Timeframe
from market_analyst.multi_timeframe import AlignmentState, MultiTimeframeTrend, TrendDirection, analyze_multi_timeframe
from market_analyst.market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias, analyze_market_structure
from market_analyst.market_regime import classify_market_regime
from market_analyst.analyst import analyze_market
from market_analyst.context import CalendarEvent
from market_analyst.decision import ExecutionQuality
from market_analyst.memory import AnalysisMemory
from market_analyst.reporting import render_telegram_analysis
from market_analyst.runner import build_snapshot


class MarketAnalysisContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.breakdown = ConfidenceBreakdown(
            technical=80,
            macro=70,
            news=65,
            liquidity=75,
            trend=85,
            execution=80,
        )

    def test_buy_requires_a_human_trade_idea(self) -> None:
        with self.assertRaises(ValueError):
            MarketAnalysis(
                asset="XAU/USD",
                created_at=datetime.now(UTC),
                decision=Decision.BUY,
                confidence=75,
                regime=MarketRegime.STRONG_TREND,
                confidence_breakdown=self.breakdown,
                summary="Incomplete analysis",
            )

    def test_no_trade_cannot_look_like_an_entry_recommendation(self) -> None:
        with self.assertRaises(ValueError):
            MarketAnalysis(
                asset="XAU/USD",
                created_at=datetime.now(UTC),
                decision=Decision.NO_TRADE,
                confidence=30,
                regime=MarketRegime.NEWS_DRIVEN,
                confidence_breakdown=self.breakdown,
                summary="NFP risk",
                trade_idea=TradeIdea(
                    entry_low=4300,
                    entry_high=4305,
                    invalidation=4295,
                    targets=(4310,),
                    risk_note="Should not exist for NO_TRADE",
                ),
            )

    def test_wait_is_a_valid_analysis_without_trade_levels(self) -> None:
        analysis = MarketAnalysis(
            asset="USD/JPY",
            created_at=datetime.now(UTC),
            decision=Decision.WAIT,
            confidence=62,
            regime=MarketRegime.COMPRESSION,
            confidence_breakdown=self.breakdown,
            summary="Wait for a confirmed breakout and retest.",
            waiting_conditions=("15M candle closes above range high",),
        )

        self.assertEqual(Decision.WAIT, analysis.decision)


class AssetIntelligenceTests(unittest.TestCase):
    def test_full_existing_universe_has_profiles(self) -> None:
        self.assertEqual(48, len(list_asset_profiles()))
        self.assertEqual(31, len(list_asset_profiles(AssetClass.FOREX)))
        self.assertEqual(10, len(list_asset_profiles(AssetClass.INDEX)))
        self.assertEqual(2, len(list_asset_profiles(AssetClass.METAL)))
        self.assertEqual(3, len(list_asset_profiles(AssetClass.ENERGY)))
        self.assertEqual(2, len(list_asset_profiles(AssetClass.CRYPTO)))

    def test_usd_jpy_has_specific_bank_of_japan_risk_context(self) -> None:
        profile = get_asset_profile("USD/JPY")
        self.assertEqual(AssetClass.FOREX, profile.asset_class)
        self.assertIn("Tokyo", profile.active_sessions)
        self.assertTrue(any("intervention" in flag.lower() for flag in profile.risk_flags))

    def test_wti_prioritizes_inventory_and_brent_context(self) -> None:
        profile = get_asset_profile("WTI")
        self.assertIn("BRENT", profile.related_assets)
        self.assertTrue(any("inventory" in item.lower() for item in profile.analysis_priorities))


class MarketDataContractTests(unittest.TestCase):
    def test_normalizer_sorts_completed_candles_and_excludes_live_candle(self) -> None:
        series = normalize_candles(
            [
                {"timestamp": "2026-08-11T09:15:00Z", "open": 100, "high": 103, "low": 99, "close": 102, "completed": True},
                {"timestamp": "2026-08-11T09:30:00Z", "open": 102, "high": 104, "low": 101, "close": 103, "completed": False},
                {"timestamp": "2026-08-11T09:00:00Z", "open": 99, "high": 101, "low": 98, "close": 100, "completed": True},
            ],
            symbol="XAU/USD",
            timeframe=Timeframe.M15,
            provider="example",
        )

        self.assertEqual(2, len(series.candles))
        self.assertEqual("2026-08-11T09:15:00+00:00", series.latest.timestamp.isoformat())

    def test_normalizer_rejects_ambiguous_or_malformed_candle_data(self) -> None:
        with self.assertRaises(MarketDataError):
            normalize_candles(
                [{"timestamp": "2026-08-11 09:00", "open": 10, "high": 11, "low": 9, "close": 10, "completed": True}],
                symbol="WTI",
                timeframe=Timeframe.H1,
                provider="example",
            )


class MultiTimeframeTrendTests(unittest.TestCase):
    def test_bullish_closed_candle_history_is_aligned(self) -> None:
        data = _snapshot({
            Timeframe.WEEKLY: _candles(100, 0.8),
            Timeframe.DAILY: _candles(100, 0.6),
            Timeframe.H4: _candles(100, 0.4),
        })

        trend = analyze_multi_timeframe(data)

        self.assertEqual(AlignmentState.ALIGNED_BULLISH, trend.state)
        self.assertEqual(TrendDirection.BULLISH, trend.direction)
        self.assertEqual(100, trend.alignment_score)

    def test_conflicting_timeframes_are_marked_mixed(self) -> None:
        data = _snapshot({
            Timeframe.DAILY: _candles(100, 0.6),
            Timeframe.H1: _candles(100, -0.4),
        })

        trend = analyze_multi_timeframe(data)

        self.assertEqual(AlignmentState.MIXED, trend.state)
        self.assertEqual(TrendDirection.BULLISH, trend.direction)
        self.assertEqual(62, trend.alignment_score)

    def test_insufficient_history_does_not_invent_a_trend(self) -> None:
        data = _snapshot({Timeframe.M15: _candles(20, 0.5)})

        trend = analyze_multi_timeframe(data)

        self.assertEqual(AlignmentState.INSUFFICIENT_DATA, trend.state)


class MarketStructureTests(unittest.TestCase):
    def test_bullish_liquidity_sweep_is_detected(self) -> None:
        candles = _from_ohlc([
            (10, 11, 9, 10), (10, 12, 9.5, 11), (11, 13, 10, 12),
            (12, 12.5, 8.5, 10.5), (10.5, 11.5, 9.5, 11), (11, 12, 10, 11.5),
            (11.5, 12, 8, 10.8),
        ])

        analysis = analyze_market_structure(candles, Timeframe.M15)

        self.assertEqual(LiquiditySweep.BULLISH, analysis.liquidity_sweep)

    def test_swing_highs_and_lows_create_pivot_zones(self) -> None:
        candles = _from_ohlc([
            (10, 11, 9, 10), (10, 12, 9.5, 11), (11, 14, 10, 13),
            (13, 13.5, 11, 12), (12, 12.5, 8, 9), (9, 11, 8.5, 10),
            (10, 13, 9, 12), (12, 12.5, 10, 11), (11, 12, 9.5, 10),
        ])

        analysis = analyze_market_structure(candles, Timeframe.H1)

        self.assertGreaterEqual(len(analysis.zones), 2)
        self.assertTrue(any(zone.kind == "support" for zone in analysis.zones))
        self.assertTrue(any(zone.kind == "resistance" for zone in analysis.zones))

    def test_short_history_is_explicitly_insufficient(self) -> None:
        analysis = analyze_market_structure(_candles(4, 0.2), Timeframe.M5)

        self.assertEqual(StructureBias.INSUFFICIENT_DATA, analysis.bias)


class MarketRegimeTests(unittest.TestCase):
    def test_high_impact_news_overrides_a_technical_regime(self) -> None:
        regime = classify_market_regime(
            _candles(40, 0.3),
            _aligned_trend(),
            _bullish_structure(),
            high_impact_news_window=True,
        )

        self.assertEqual(MarketRegime.NEWS_DRIVEN, regime.regime)

    def test_aligned_trend_and_structure_create_strong_trend_regime(self) -> None:
        regime = classify_market_regime(_candles(40, 0.3), _aligned_trend(), _bullish_structure())

        self.assertEqual(MarketRegime.STRONG_TREND, regime.regime)

    def test_low_recent_volatility_is_compression(self) -> None:
        candles = _variable_range_candles([1] * 35 + [0.2] * 5)
        regime = classify_market_regime(candles, _aligned_trend(), _bullish_structure())

        self.assertEqual(MarketRegime.COMPRESSION, regime.regime)


class AnalystWorkflowTests(unittest.TestCase):
    def test_high_impact_event_produces_no_trade_analysis_and_report(self) -> None:
        created_at = datetime(2026, 8, 11, 12, tzinfo=UTC)
        analysis = analyze_market(
            _snapshot({Timeframe.H1: _candles(60, 0.3), Timeframe.DAILY: _candles(60, 0.3)}),
            created_at=created_at,
            events=(CalendarEvent("US CPI", created_at + timedelta(minutes=10), "high", ("USD",)),),
            execution=ExecutionQuality(90, True, True),
        )

        self.assertEqual(Decision.NO_TRADE, analysis.decision)
        self.assertIn("NO TRADE", render_telegram_analysis(analysis))

    def test_memory_records_manual_outcome_and_returns_statistics(self) -> None:
        analysis = analyze_market(
            _snapshot({Timeframe.H1: _candles(60, 0.3), Timeframe.DAILY: _candles(60, 0.3)}),
            created_at=datetime(2026, 8, 11, 12, tzinfo=UTC),
            execution=ExecutionQuality(90, True, True),
        )
        with TemporaryDirectory() as directory:
            memory = AnalysisMemory(Path(directory) / "memory.db")
            analysis_id = memory.record(analysis)
            memory.record_outcome(analysis_id, "WIN", 1.5)
            stats = memory.condition_statistics("XAU/USD")

        self.assertEqual(1, stats["sample_size"])
        self.assertEqual(100.0, stats["win_rate"])

    def test_runner_excludes_the_provider_live_candle(self) -> None:
        def fetcher(symbol, interval, limit):
            return [
                {"datetime": "2026-08-11T10:00:00+00:00", "open": 10, "high": 11, "low": 9, "close": 10.5},
                {"datetime": "2026-08-11T10:15:00+00:00", "open": 10.5, "high": 12, "low": 10, "close": 11.5},
            ]

        snapshot = build_snapshot("XAU/USD", fetcher, timeframes=(Timeframe.M15,))

        self.assertEqual(1, len(snapshot.get(Timeframe.M15).candles))


def _candles(count: int, increment: float) -> tuple[Candle, ...]:
    start = datetime(2026, 8, 1, tzinfo=UTC)
    return tuple(
        Candle(
            timestamp=start + timedelta(minutes=15 * index),
            open=100 + increment * index,
            high=101 + increment * index,
            low=99 + increment * index,
            close=100.5 + increment * index,
        )
        for index in range(count)
    )


def _snapshot(series_by_timeframe):
    fetched_at = datetime.now(UTC)
    return MultiTimeframeData(
        symbol="XAU/USD",
        series={
            timeframe: CandleSeries(
                symbol="XAU/USD",
                timeframe=timeframe,
                candles=candles,
                provider="test",
                fetched_at=fetched_at,
            )
            for timeframe, candles in series_by_timeframe.items()
        },
        fetched_at=fetched_at,
    )


def _from_ohlc(rows) -> tuple[Candle, ...]:
    start = datetime(2026, 8, 1, tzinfo=UTC)
    return tuple(
        Candle(
            timestamp=start + timedelta(minutes=15 * index),
            open=open_price,
            high=high,
            low=low,
            close=close,
        )
        for index, (open_price, high, low, close) in enumerate(rows)
    )


def _aligned_trend():
    return MultiTimeframeTrend(
        symbol="XAU/USD",
        state=AlignmentState.ALIGNED_BULLISH,
        direction=TrendDirection.BULLISH,
        alignment_score=90,
        assessments={},
        rationale=(),
    )


def _bullish_structure():
    return MarketStructureAnalysis(
        timeframe=Timeframe.H1,
        bias=StructureBias.BULLISH,
        swing_highs=(),
        swing_lows=(),
        zones=(),
        liquidity_sweep=LiquiditySweep.NONE,
        rationale=("Test fixture with confirmed bullish structure.",),
    )


def _variable_range_candles(ranges) -> tuple[Candle, ...]:
    start = datetime(2026, 8, 1, tzinfo=UTC)
    return tuple(
        Candle(
            timestamp=start + timedelta(hours=index),
            open=100,
            high=100 + candle_range / 2,
            low=100 - candle_range / 2,
            close=100,
        )
        for index, candle_range in enumerate(ranges)
    )


if __name__ == "__main__":
    unittest.main()
