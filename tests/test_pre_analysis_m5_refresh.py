"""In-scan M5 boundary refresh regressions."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from market_analyst.analyst import analyze_market
from market_analyst.app import _candidate_raw_direction, _pre_analysis_m5_check
from market_analyst.decision import ExecutionQuality
from market_analyst.market_data import evaluate_freshness
from market_analyst.models import Candle, Timeframe
from market_analyst.multi_timeframe import TrendDirection, analyze_multi_timeframe
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.runner import build_provider_snapshot
from market_analyst.yfinance_provider import YFinanceProvider


def test_same_expected_m5_boundary_does_not_refresh_or_request(caplog):
    provider = _RefreshStub()
    initial = datetime(2026, 8, 17, 16, 55, tzinfo=UTC)
    with caplog.at_level(logging.INFO, logger="market_analyst"):
        result = _pre_analysis_m5_check(
            provider, ("EUR/USD", "USD/JPY"), initial,
            datetime(2026, 8, 17, 17, 4, 59, tzinfo=UTC),
        )
    assert provider.calls == []
    assert result == {"requested": (), "updated": (), "failed": ()}
    assert "new_candle_closed=false | refresh_required=false" in caplog.text
    assert "M5_PRE_ANALYSIS_REFRESH" not in caplog.text


def test_new_expected_m5_boundary_triggers_one_m5_refresh(caplog):
    provider = _RefreshStub()
    initial = datetime(2026, 8, 17, 16, 55, tzinfo=UTC)
    with caplog.at_level(logging.INFO, logger="market_analyst"):
        result = _pre_analysis_m5_check(
            provider, ("EUR/USD", "USD/JPY"), initial,
            datetime(2026, 8, 17, 17, 5, 18, tzinfo=UTC),
        )
    assert provider.calls == [
        (("EUR/USD", "USD/JPY"), datetime(2026, 8, 17, 17, 0, tzinfo=UTC)),
    ]
    assert len(result["updated"]) == 2
    assert "new_candle_closed=true | refresh_required=true" in caplog.text
    assert "symbols_requested=2 | symbols_updated=2 | symbols_failed=0" in caplog.text


def test_refreshed_snapshot_uses_new_m5_trend_direction():
    provider = _DirectionalProvider()
    before = build_provider_snapshot(
        "EUR/USD", provider, limit=60, timeframes=(Timeframe.M5,),
    )
    before_trend = analyze_multi_timeframe(before)
    _pre_analysis_m5_check(
        provider, ("EUR/USD",),
        datetime(2026, 8, 17, 16, 55, tzinfo=UTC),
        datetime(2026, 8, 17, 17, 5, 18, tzinfo=UTC),
    )
    after = build_provider_snapshot(
        "EUR/USD", provider, limit=60, timeframes=(Timeframe.M5,),
    )
    after_trend = analyze_multi_timeframe(after)

    assert before_trend.assessments[Timeframe.M5].direction == TrendDirection.BULLISH
    assert after_trend.assessments[Timeframe.M5].direction == TrendDirection.BEARISH
    assert after.get(Timeframe.M5).latest.timestamp == datetime(2026, 8, 17, 17, 0, tzinfo=UTC)


def test_failed_required_refresh_keeps_old_cache_not_fresh():
    evaluation = evaluate_freshness(
        datetime(2026, 8, 17, 16, 55, tzinfo=UTC),
        datetime(2026, 8, 17, 17, 0, tzinfo=UTC),
        900, True, "UNAVAILABLE", True,
        now=datetime(2026, 8, 17, 17, 5, 18, tzinfo=UTC),
    )
    assert evaluation.data_fresh is False
    assert evaluation.reason == "EXPECTED_CANDLE_REFRESH_FAILED"


def test_yahoo_pre_analysis_path_batches_only_m5():
    with TemporaryDirectory() as directory:
        provider = YFinanceProvider(cache_path=Path(directory) / "yf.db")
        provider._refresh_batch = Mock()
        expected = datetime(2026, 8, 17, 17, 0, tzinfo=UTC)
        with patch("market_analyst.yfinance_provider._yahoo_market_is_open", return_value=True), \
             patch.object(provider, "cached_candles", return_value=()):
            result = provider.prepare_m5_refresh(
                ("EUR/USD", "GBP/USD"), expected, limit=60,
            )

    assert provider._refresh_batch.call_count == 1
    args = provider._refresh_batch.call_args.args
    assert args[1] == Timeframe.M5
    assert set(args[0]) == {"EUR/USD", "GBP/USD"}
    assert set(result["failed"]) == {"EUR/USD", "GBP/USD"}


def test_same_candle_inputs_leave_all_trade_outputs_unchanged():
    provider = _DirectionalProvider()
    created_at = datetime(2026, 8, 17, 17, 4, 59, tzinfo=UTC)
    before = analyze_market(
        build_provider_snapshot(
            "EUR/USD", provider, limit=60, timeframes=(Timeframe.M5,),
        ),
        created_at=created_at,
        execution=ExecutionQuality(80, True, True),
    )

    _pre_analysis_m5_check(
        provider, ("EUR/USD",),
        datetime(2026, 8, 17, 16, 55, tzinfo=UTC), created_at,
    )
    after = analyze_market(
        build_provider_snapshot(
            "EUR/USD", provider, limit=60, timeframes=(Timeframe.M5,),
        ),
        created_at=created_at,
        execution=ExecutionQuality(80, True, True),
    )

    assert provider.calls == []
    assert _strategy_fingerprint(after) == _strategy_fingerprint(before)


def test_provider_success_without_expected_m5_is_recorded_as_refresh_failure():
    expected = datetime(2026, 8, 17, 17, 0, tzinfo=UTC)
    yahoo = Mock()
    yahoo.prepare_m5_refresh.return_value = {
        "requested": ("EUR/USD",), "updated": (), "failed": ("EUR/USD",),
    }
    yahoo._scan_refresh = {("EUR/USD", Timeframe.M5): "SUCCESS"}
    yahoo.freshness_metadata.return_value = {}
    router = HybridMarketDataProvider(Mock(), yahoo, Mock(configured=False))

    result = router.refresh_m5(("EUR/USD",), expected, limit=60)
    metadata = router.freshness_metadata("EUR/USD", Timeframe.M5, 60)

    assert result["updated"] == () and result["failed"] == ("EUR/USD",)
    assert metadata["refresh_result"] == "PRE_ANALYSIS_REFRESH_FAILED"
    assert metadata["cache_used"] is True


class _RefreshStub:
    def __init__(self):
        self.calls = []

    def refresh_m5(self, symbols, expected):
        symbols = tuple(symbols)
        self.calls.append((symbols, expected))
        return {"requested": symbols, "updated": symbols, "failed": ()}


class _DirectionalProvider(_RefreshStub):
    def __init__(self):
        super().__init__()
        self.candles = _trend_candles(
            datetime(2026, 8, 17, 16, 55, tzinfo=UTC), bullish=True,
        )

    def refresh_m5(self, symbols, expected):
        result = super().refresh_m5(symbols, expected)
        self.candles = _trend_candles(expected, bullish=False)
        return result

    def get_completed_candles(self, _symbol, timeframe, _limit, **_kwargs):
        assert timeframe == Timeframe.M5
        return self.candles

    def effective_provider_name(self, _symbol, _timeframe=None):
        return "test"


def _trend_candles(latest: datetime, *, bullish: bool):
    start = latest - timedelta(minutes=5 * 59)
    result = []
    for index in range(60):
        close = 100 + index if bullish else 160 - index
        result.append(Candle(
            start + timedelta(minutes=5 * index), close - .2, close + .5,
            close - .5, close,
        ))
    return tuple(result)


def _strategy_fingerprint(analysis):
    idea = analysis.trade_idea
    validation = analysis.trade_plan_validation
    return (
        _candidate_raw_direction(analysis),
        analysis.confidence,
        analysis.setup_quality,
        analysis.decision,
        idea.invalidation if idea else None,
        tuple(idea.targets) if idea else (),
        tuple(validation.tp_rr_values) if validation else (),
    )
