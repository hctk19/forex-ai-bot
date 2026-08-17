"""Bounded Yahoo history and quota-free quality-tier signal regressions."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from market_analyst.app import _data_unavailable_cause
from market_analyst.context import ContextAssessment
from market_analyst.contextual_evidence import CorrelationAssessment
from market_analyst.decision import ExecutionQuality, decide
from market_analyst.market_regime import RegimeAssessment
from market_analyst.market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias
from market_analyst.models import Decision, MarketRegime, PriceZone, SetupQuality, Timeframe, WaitSeverity
from market_analyst.multi_timeframe import AlignmentState, MultiTimeframeTrend, TimeframeTrend, TrendDirection
from market_analyst.price_action import PriceActionAssessment, PriceActionSignal
from market_analyst.runner import build_provider_snapshot
from market_analyst.technical_evidence import AdxState, EvidenceDirection, TechnicalAssessment, analyze_technical
from market_analyst.yfinance_provider import REQUIRED_HISTORY, YFinanceProvider, _select_ticker_frame


def test_batch_market_missing_rows_are_not_corruption_and_tail_is_bounded():
    index = _index("1h", 1000)
    valid = _values(1000)
    columns = {}
    for ticker in ("EURUSD=X", "BTC-USD"):
        columns[("Open", ticker)] = valid
        columns[("High", ticker)] = [item + .1 for item in valid]
        columns[("Low", ticker)] = [item - .1 for item in valid]
        columns[("Close", ticker)] = valid
        columns[("Volume", ticker)] = [0] * 1000
    frame = pd.DataFrame(columns, index=index)
    frame.loc[index[:500], pd.IndexSlice[:, "EURUSD=X"]] = float("nan")
    with TemporaryDirectory() as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        selected = _select_ticker_frame(frame, "EURUSD=X", 2)
        candles = provider._normalize_frame("EUR/USD", Timeframe.H1, selected, required_rows=400)
        stats = provider.sanitize_stats("EUR/USD", Timeframe.H1)
    assert len(candles) == 400
    assert stats.raw_rows == 1000
    assert stats.market_missing_rows == 500
    assert stats.invalid_dropped == 0


def test_required_history_retains_ema200_margin_and_bounds_analyzer_rows():
    with TemporaryDirectory() as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        downloads = []

        def download(_ticker, interval, _period):
            downloads.append(interval)
            return _frame(interval, 1500 if interval == "1h" else 500)

        provider._download = download
        snapshot = build_provider_snapshot("EUR/USD", provider)
        counts = {timeframe: len(series.candles) for timeframe, series in snapshot.series.items()}
        technical = analyze_technical(snapshot.get(Timeframe.H1).candles)
        metrics = provider.scan_metrics()
    assert counts[Timeframe.WEEKLY] == REQUIRED_HISTORY[Timeframe.WEEKLY]
    assert counts[Timeframe.DAILY] == REQUIRED_HISTORY[Timeframe.DAILY]
    assert counts[Timeframe.H1] == REQUIRED_HISTORY[Timeframe.H1]
    assert counts[Timeframe.M15] == REQUIRED_HISTORY[Timeframe.M15]
    assert counts[Timeframe.M5] == REQUIRED_HISTORY[Timeframe.M5]
    assert 260 <= counts[Timeframe.H4] <= REQUIRED_HISTORY[Timeframe.H4]
    assert max(counts.values()) <= 400
    assert metrics["rows_passed_to_analyzer"] == sum(counts.values())
    assert technical.quality_score > 0
    assert downloads.count("1h") == 1


def test_quality_tiers_are_actionable_without_any_daily_quota():
    a_plus = _decision("A_PLUS", adx=35, previous=30, regime=MarketRegime.STRONG_TREND)
    grade_a = _decision("A", adx=22, previous=24, regime=MarketRegime.WEAK_TREND)
    grade_b = _decision("B", adx=22, previous=24, regime=MarketRegime.WEAK_TREND, execution_score=40, technical_bias=False)
    assert (a_plus.decision, a_plus.setup_quality) == (Decision.BUY, SetupQuality.A_PLUS)
    assert (grade_a.decision, grade_a.setup_quality) == (Decision.BUY, SetupQuality.A)
    assert (grade_b.decision, grade_b.setup_quality, grade_b.wait_severity) == (Decision.WAIT, SetupQuality.B, WaitSeverity.NOT_READY)


def test_one_mild_correlation_conflict_does_not_kill_good_setup():
    result = _decision(
        "SOFT", adx=35, previous=30, regime=MarketRegime.STRONG_TREND,
        correlation=CorrelationAssessment(EvidenceDirection.BEARISH, 60, (), ("hafif çelişki",)),
    )
    assert result.decision == Decision.BUY
    assert result.setup_quality == SetupQuality.A


def test_weekly_background_disagreement_does_not_cancel_aligned_intraday_setup():
    assessments = {
        Timeframe.WEEKLY: TimeframeTrend(Timeframe.WEEKLY, TrendDirection.BEARISH, 30, 100, 99, 101, "arka plan ters"),
        Timeframe.H1: TimeframeTrend(Timeframe.H1, TrendDirection.BULLISH, 70, 100, 101, 99, "H1 yükseliş"),
        Timeframe.M15: TimeframeTrend(Timeframe.M15, TrendDirection.BULLISH, 65, 100, 101, 99, "M15 yükseliş"),
        Timeframe.M5: TimeframeTrend(Timeframe.M5, TrendDirection.BULLISH, 60, 100, 101, 99, "M5 yükseliş"),
    }
    mixed = MultiTimeframeTrend("MIXED", AlignmentState.MIXED, TrendDirection.BULLISH, 75, assessments, ("hafif HTF çelişkisi",))
    result = _decision(
        "MIXED", adx=35, previous=30, regime=MarketRegime.STRONG_TREND,
        trend_override=mixed,
    )
    assert result.decision == Decision.BUY


def test_hard_blocker_still_blocks_and_is_labeled():
    result = _decision("BLOCKED", adx=35, previous=30, regime=MarketRegime.STRONG_TREND, fresh=False)
    assert result.decision == Decision.NO_TRADE
    assert result.wait_severity == WaitSeverity.HARD_BLOCK


def test_twenty_independent_high_quality_setups_all_remain_actionable():
    results = [
        _decision(f"ASSET-{item}", adx=35, previous=30, regime=MarketRegime.STRONG_TREND)
        for item in range(20)
    ]
    assert len(results) == 20
    assert all(item.decision == Decision.BUY and item.setup_quality == SetupQuality.A_PLUS for item in results)


def test_runtime_has_no_minimum_or_maximum_daily_signal_quota():
    source = (Path(__file__).parents[1] / "config.py").read_text(encoding="utf-8")
    assert "MAX_SIGNALS_PER_DAY" not in source
    assert "MIN_SIGNALS_PER_DAY" not in source
    assert "DAILY_SIGNAL_CAP" not in source


def test_zero_valid_quality_setups_produce_zero_buy_sell():
    results = [
        _decision(f"WEAK-{item}", adx=22, previous=24, regime=MarketRegime.WEAK_TREND, execution_score=40, technical_bias=False)
        for item in range(20)
    ]
    assert sum(item.decision in {Decision.BUY, Decision.SELL} for item in results) == 0


def test_data_unavailable_root_causes_are_observable():
    assert _data_unavailable_cause(Exception("Yahoo sanitized history insufficient")) == "INSUFFICIENT_VALID_HISTORY"
    assert _data_unavailable_cause(Exception("TwelveData provider cooldown")) == "RATE_LIMITED"
    assert _data_unavailable_cause(Exception("incomplete snapshot; missing 5m")) == "TIMEFRAME_MISSING"
    assert _data_unavailable_cause(Exception("No Yahoo Finance catalogue mapping")) == "YAHOO_MAPPING_OR_DATA"
    assert _data_unavailable_cause(Exception("TWELVEDATA_SYMBOL_NOT_FOUND")) == "TWELVEDATA_SYMBOL_NOT_FOUND"
    assert _data_unavailable_cause(Exception("TWELVEDATA_INTERVAL_UNSUPPORTED")) == "TWELVEDATA_INTERVAL_UNSUPPORTED"
    assert _data_unavailable_cause(Exception("INSUFFICIENT_DAILY_FOR_WEEKLY_RESAMPLE")) == "INSUFFICIENT_DAILY_FOR_WEEKLY_RESAMPLE"


def _decision(symbol, *, adx, previous, regime, execution_score=90, technical_bias=True, fresh=True, correlation=None, trend_override=None):
    trend = trend_override or MultiTimeframeTrend(
        symbol, AlignmentState.ALIGNED_BULLISH, TrendDirection.BULLISH, 90, {}, ("uyumlu",),
    )
    structure = MarketStructureAnalysis(
        Timeframe.H1, StructureBias.BULLISH, (), (),
        (
            PriceZone("support", 98.8, 99.3, Timeframe.H1, "support", 80, "test"),
            PriceZone("resistance", 104, 106, Timeframe.H1, "resistance", 80, "test"),
        ),
        LiquiditySweep.NONE, ("bullish",),
    )
    technical = TechnicalAssessment(
        (), 60 if technical_bias else 45, 10 if technical_bias else 43, 65, 1.0, 1.0,
        adx, previous, (adx - previous) / 3,
        AdxState.STRONG_RISING if adx > previous else AdxState.WEAK_FALLING, (),
    )
    price_action = PriceActionAssessment(
        (PriceActionSignal("displacement", EvidenceDirection.BULLISH, 85, "test"),),
        85, 0, 85, "discount", ("bullish displacement",),
    )
    return decide(
        symbol=symbol, created_at=datetime.now(UTC), price=100, trend=trend,
        structure=structure, regime=RegimeAssessment(regime, 75, ("regime",)),
        context=ContextAssessment(50, 50, (), (), (), ()),
        execution=ExecutionQuality(execution_score, None, fresh), technical=technical,
        price_action=price_action, correlation=correlation,
    )


def _values(count):
    return [100 + item * .01 for item in range(count)]


def _index(interval, count):
    step = {"1wk": timedelta(days=7), "1d": timedelta(days=1), "1h": timedelta(hours=1), "15m": timedelta(minutes=15), "5m": timedelta(minutes=5)}[interval]
    end = datetime.now(UTC) - step * 2
    return pd.DatetimeIndex([end - step * (count - 1 - item) for item in range(count)])


def _frame(interval, count):
    values = _values(count)
    return pd.DataFrame(
        {"Open": values, "High": [item + .1 for item in values], "Low": [item - .1 for item in values], "Close": values, "Volume": [0] * count},
        index=_index(interval, count),
    )
