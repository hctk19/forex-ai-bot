"""Production-path tests for the final semantic-cache and signal-memory wiring."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import unittest

import pandas as pd

from market_analyst.app import _apply_data_freshness_gate, _refresh_policy, _update_pending_signals, scan_once
from market_analyst.assets import get_asset_profile
from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import CandleSeries, MarketDataUnavailable, MultiTimeframeData
from market_analyst.memory import AnalysisMemory
from market_analyst.models import (
    Candle, ConfidenceBreakdown, Decision, MarketAnalysis, MarketRegime, Timeframe, TradeIdea,
)
from market_analyst.news_macro import AssetImpact, Direction, NewsMacroIntelligence, SemanticAssessment, SourceArticle
from market_analyst.semantic_news_cache import PersistentSemanticNewsCache
from market_analyst.yfinance_provider import YFinanceProvider


class CountingInterpreter:
    api_key = "test-key"
    model = "test-model"

    def __init__(self):
        self.calls = 0

    def assess(self, article, assets):
        self.calls += 1
        return SemanticAssessment(
            article, "macro", article.headline,
            (AssetImpact("XAU/USD", Direction.NEUTRAL, 20, "test"),), 80,
        )


class UnavailableProvider:
    def get_completed_candles(self, symbol, timeframe, limit, **kwargs):
        raise MarketDataUnavailable("test data unavailable")


class SemanticNewsProductionPathTests(unittest.TestCase):
    def test_48_assets_interpret_each_unique_article_only_once_across_scans(self):
        now = datetime(2026, 8, 12, tzinfo=UTC)
        articles = tuple(
            SourceArticle(f"Article {index}", "Test wire", f"https://example.com/{index}?utm_source=rss", now)
            for index in range(10)
        )
        interpreter = CountingInterpreter()
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "V2_STATE_DIR": directory, "OPENAI_API_KEY": "", "V2_TELEGRAM_ENABLED": "false",
        }):
            first = scan_once(
                provider=UnavailableProvider(), articles=articles, calendar=(), observations=(),
                semantic_interpreter=interpreter,
            )
            first_calls = interpreter.calls
            second = scan_once(
                provider=UnavailableProvider(), articles=articles, calendar=(), observations=(),
                semantic_interpreter=interpreter,
            )
            second_calls = interpreter.calls - first_calls
            extra = SourceArticle("Article 10", "Test wire", "https://example.com/10", now)
            scan_once(
                provider=UnavailableProvider(), articles=articles + (extra,), calendar=(), observations=(),
                semantic_interpreter=interpreter,
            )
            third_calls = interpreter.calls - first_calls - second_calls

        self.assertEqual(48, first["DATA_UNAVAILABLE"])
        self.assertEqual(48, second["DATA_UNAVAILABLE"])
        self.assertEqual(10, first_calls)
        self.assertEqual(0, second_calls)
        self.assertEqual(1, third_calls)

    def test_missing_api_key_never_calls_interpreter(self):
        interpreter = CountingInterpreter()
        interpreter.api_key = ""
        article = SourceArticle("No key", "Test", "https://example.com/no-key", datetime.now(UTC))
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"V2_STATE_DIR": directory}):
            scan_once(
                provider=UnavailableProvider(), articles=(article,), calendar=(), observations=(),
                semantic_interpreter=interpreter,
            )
        self.assertEqual(0, interpreter.calls)

    def test_temporary_unavailable_result_retries_after_ttl(self):
        class FlakyInterpreter(CountingInterpreter):
            def assess(self, article, assets):
                self.calls += 1
                if self.calls == 1:
                    return None
                return SemanticAssessment(article, "macro", "recovered", (), 70)

        article = SourceArticle("Temporary error", "Test", "https://example.com/retry", datetime.now(UTC))
        interpreter = FlakyInterpreter()
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"OPENAI_UNAVAILABLE_RETRY_SEC": "1800"}):
            database = Path(directory) / "cache.db"
            cache = PersistentSemanticNewsCache(database, interpreter, ("XAU/USD",))
            self.assertEqual(1, cache.interpret((article,)).metrics.openai_calls)
            self.assertEqual(0, cache.interpret((article,)).metrics.openai_calls)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute(
                    "UPDATE semantic_news_cache SET interpreted_at=?",
                    ((datetime.now(UTC) - timedelta(minutes=31)).isoformat(),),
                )
            retried = cache.interpret((article,))
        self.assertEqual(1, retried.metrics.openai_calls)
        self.assertEqual(1, len(retried.assessments))

    def test_cached_assessment_does_not_report_missing_interpreter(self):
        article = SourceArticle("Cached", "Test", "https://example.com/cached", datetime.now(UTC))
        assessment = SemanticAssessment(
            article, "macro", "cached assessment",
            (AssetImpact("XAU/USD", Direction.BULLISH, 50, "cached"),), 80,
        )
        context = NewsMacroIntelligence().build(
            "XAU/USD", (article,), (), (), None, assessments=(assessment,),
        )
        self.assertFalse(any("No semantic interpreter is configured" in note for note in context.data_quality_notes))


class PostSignalRuntimeTests(unittest.TestCase):
    def test_15m_1h_4h_snapshots_wait_for_due_time_and_exclude_future_candles(self):
        created = datetime(2026, 8, 12, tzinfo=UTC)
        with TemporaryDirectory() as directory:
            memory = AnalysisMemory(Path(directory) / "memory.db")
            analysis = _actionable_analysis(created)
            analysis_id = memory.record(analysis)
            memory.register_pending_signal(analysis_id, analysis)
            candles = []
            for index in range(49):
                price = 100.5 + index * .01
                high = price + .05
                if index == 10:
                    high = 999.0
                candles.append(Candle(created + timedelta(minutes=5 * index), price, high, price - .05, price))
            snapshot = MultiTimeframeData(
                "XAU/USD",
                {Timeframe.M5: CandleSeries("XAU/USD", Timeframe.M5, tuple(candles), "test", created + timedelta(hours=5))},
                created + timedelta(hours=5),
            )

            _update_pending_signals(memory, "XAU/USD", snapshot, created + timedelta(minutes=14))
            self.assertEqual(0, _snapshot_count(memory.database_path))
            _update_pending_signals(memory, "XAU/USD", snapshot, created + timedelta(minutes=15))
            first = _snapshots(memory.database_path)
            self.assertEqual(["15m"], [row[0] for row in first])
            self.assertLess(first[0][1], 1.0, "a candle after the 15m horizon leaked into MFE")
            _update_pending_signals(memory, "XAU/USD", snapshot, created + timedelta(hours=1))
            self.assertEqual(["15m", "1h"], [row[0] for row in _snapshots(memory.database_path)])
            _update_pending_signals(memory, "XAU/USD", snapshot, created + timedelta(hours=4))
            self.assertEqual(["15m", "1h", "4h"], [row[0] for row in _snapshots(memory.database_path)])

    def test_disabled_telegram_analyses_are_not_registered_as_sent_trades(self):
        now = datetime.now(UTC).replace(second=0, microsecond=0)
        analysis = _actionable_analysis(now)
        candle = Candle(now - timedelta(minutes=10), 100, 101, 99, 100.5)
        snapshot = MultiTimeframeData("XAU/USD", {
            timeframe: CandleSeries("XAU/USD", timeframe, (candle,), "test", now)
            for timeframe in (Timeframe.M5, Timeframe.M15, Timeframe.H1)
        }, now)

        class Provider:
            def __init__(self):
                self.live_quote_calls = 0
            def execution_quality(self, snapshot, allow_http=True):
                if allow_http:
                    self.live_quote_calls += 1
                return ExecutionQuality(80, True, True)

        provider = Provider()
        with TemporaryDirectory() as directory, patch.dict("os.environ", {
            "V2_STATE_DIR": directory, "V2_TELEGRAM_ENABLED": "false", "SYMBOL_SIGNAL_COOLDOWN_MINUTES": "60",
        }), patch("market_analyst.app.list_asset_profiles", return_value=(SimpleNamespace(
            symbol="XAU/USD", preferred_timeframes=(Timeframe.M5,), asset_class="commodity",
        ),)), patch("market_analyst.app.build_provider_snapshot", return_value=snapshot), \
             patch("market_analyst.app.analyze_market", return_value=analysis):
            scan_once(provider=provider, articles=(), calendar=(), observations=())
            scan_once(provider=provider, articles=(), calendar=(), observations=())
            database = Path(directory) / "market_analyst.db"
            with closing(sqlite3.connect(database)) as connection:
                analyses = connection.execute("SELECT COUNT(*) FROM analyses").fetchone()[0]
                pending = connection.execute("SELECT COUNT(*) FROM pending_signals").fetchone()[0]
        self.assertEqual(2, analyses)
        self.assertEqual(0, pending)
        self.assertEqual(2, provider.live_quote_calls)


class DataFreshnessPolicyTests(unittest.TestCase):
    class RouterStub:
        def provider_name(self, symbol):
            return "twelvedata" if symbol in {"XAU/USD", "XAG/USD", "WTI", "BRENT"} else "yfinance"

        def cache_fetched_at(self, symbol, timeframe, limit):
            return self.fetched_at

    def test_twelvedata_asset_tier_cadences_during_active_session(self):
        now = datetime(2026, 8, 12, 13, tzinfo=UTC)
        router = self.RouterStub()
        expected = {
            "XAU/USD": 900, "XAG/USD": 900, "WTI": 1800, "BRENT": 1800,
        }
        for symbol, m5_seconds in expected.items():
            policy = _refresh_policy(get_asset_profile(symbol), router, now)
            self.assertEqual(m5_seconds, policy[Timeframe.M5], symbol)
            self.assertEqual(7200 if symbol in expected and symbol in {"XAU/USD", "XAG/USD", "WTI", "BRENT"} else 14400, policy[Timeframe.M15], symbol)
            self.assertEqual(14400 if symbol in {"XAU/USD", "XAG/USD", "WTI", "BRENT"} else 21600, policy[Timeframe.H1], symbol)

        natgas = _refresh_policy(get_asset_profile("NATGAS"), router, now)
        self.assertEqual(900, natgas[Timeframe.M5])
        self.assertEqual(1800, natgas[Timeframe.M15])
        self.assertEqual(7200, natgas[Timeframe.H1])

    def test_stale_intraday_closed_candle_blocks_actionable_signal(self):
        now = datetime(2026, 8, 12, 13, tzinfo=UTC)
        old = now - timedelta(minutes=70)
        candle = Candle(old, 100, 101, 99, 100.5)
        snapshot = MultiTimeframeData("XAU/USD", {
            timeframe: CandleSeries("XAU/USD", timeframe, (candle,), "test", now)
            for timeframe in (Timeframe.M5, Timeframe.M15, Timeframe.H1)
        }, now)
        router = self.RouterStub()
        router.fetched_at = now
        result = _apply_data_freshness_gate(
            _actionable_analysis(now), get_asset_profile("XAU/USD"), router, snapshot, now,
        )
        self.assertEqual(Decision.WAIT, result.decision)
        self.assertIn("Yeni bir işlem girişi için kısa vadeli piyasa verisi yeterince güncel değil", result.summary)


class YFinanceSharedHourlyCacheTests(unittest.TestCase):
    def test_h4_then_h1_uses_one_large_hourly_download(self):
        with TemporaryDirectory() as directory:
            provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            now = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
            index = pd.DatetimeIndex([now - timedelta(hours=1100 - item) for item in range(1100)])
            values = [100 + item * .01 for item in range(1100)]
            frame = pd.DataFrame({
                "Open": values, "High": [item + .1 for item in values],
                "Low": [item - .1 for item in values], "Close": values, "Volume": [1] * 1100,
            }, index=index)
            calls = []
            provider._download = lambda ticker, interval, period: calls.append((ticker, interval)) or frame.copy()
            provider.get_completed_candles("EUR/USD", Timeframe.H4, 260)
            provider.get_completed_candles("EUR/USD", Timeframe.H1, 260)
        self.assertEqual([("EURUSD=X", "1h")], calls)

    def test_batch_refresh_is_reused_by_second_scan(self):
        with TemporaryDirectory() as directory:
            provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
            calls = []
            provider._download_batch = lambda tickers, interval, period: _batch_frame(tickers, interval, calls)
            policy = {
                timeframe: 900 for timeframe in (Timeframe.WEEKLY, Timeframe.DAILY, Timeframe.H4, Timeframe.H1, Timeframe.M15, Timeframe.M5)
            }
            policies = {"EUR/USD": policy, "GBP/USD": policy}
            provider.prepare_scan(policies)
            first = len(calls)
            provider.prepare_scan(policies)
        self.assertEqual(5, first)
        self.assertEqual(first, len(calls))


def _actionable_analysis(created_at):
    return MarketAnalysis(
        "XAU/USD", created_at, Decision.BUY, 80, MarketRegime.STRONG_TREND,
        ConfidenceBreakdown(80, 70, 70, 70, 80, 70), "test signal",
        trade_idea=TradeIdea(100, 101, 98, (103, 105), "manual only"),
    )


def _snapshot_count(database_path):
    with closing(sqlite3.connect(database_path)) as connection:
        return connection.execute("SELECT COUNT(*) FROM signal_snapshots").fetchone()[0]


def _snapshots(database_path):
    with closing(sqlite3.connect(database_path)) as connection:
        return connection.execute(
            "SELECT horizon,max_favorable_excursion FROM signal_snapshots "
            "ORDER BY CASE horizon WHEN '15m' THEN 1 WHEN '1h' THEN 2 ELSE 3 END",
        ).fetchall()


def _batch_frame(tickers, interval, calls):
    calls.append((tuple(tickers), interval))
    now = datetime.now(UTC)
    step = {"1wk": timedelta(days=7), "1d": timedelta(days=1), "1h": timedelta(hours=1), "15m": timedelta(minutes=15), "5m": timedelta(minutes=5)}[interval]
    count = 1100 if interval == "1h" else 300
    index = pd.DatetimeIndex([now - step * (count - item) for item in range(count)])
    columns = {}
    for ticker in tickers:
        values = [100 + item * .01 for item in range(count)]
        columns[("Open", ticker)] = values
        columns[("High", ticker)] = [item + .1 for item in values]
        columns[("Low", ticker)] = [item - .1 for item in values]
        columns[("Close", ticker)] = values
        columns[("Volume", ticker)] = [1] * count
    return pd.DataFrame(columns, index=index)


if __name__ == "__main__":
    unittest.main()
