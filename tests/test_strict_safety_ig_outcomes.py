"""Regressions for strict no-AI delivery, IG execution, and honest outcomes.

The module intentionally uses only the Python standard library so its core
checks can also run in restricted build environments without pytest plugins.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from market_analyst.app import _finalize_pending_analyses, _update_pending_signals
from market_analyst.decision import ExecutionQuality
from market_analyst.ig_provider import IGMarket, IGMarketDataProvider, _select_market
from market_analyst.market_data import CandleSeries, MultiTimeframeData
from market_analyst.memory import AnalysisMemory
from market_analyst.models import (
    Candle,
    ConfidenceBreakdown,
    Decision,
    MarketAnalysis,
    MarketRegime,
    SetupQuality,
    Timeframe,
    TradeIdea,
    TradePlanValidation,
)
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.signal_safety import assess_live_execution, assess_signal_safety
from market_analyst.yfinance_provider import _expected_latest_completed_candle


NOW = datetime(2026, 8, 25, 12, 38, tzinfo=UTC)


def _analysis(
    symbol: str = "EUR/USD",
    *,
    decision: Decision = Decision.BUY,
    confidence: int = 70,
    regime: MarketRegime = MarketRegime.STRONG_TREND,
    dominant: float = 85,
    opposing: float = 5,
    bb: float = .65,
    rsi: float = 58,
    macd: str | None = None,
    stop_atr: float = 1.4,
    entry_low: float = 1.099,
    entry_high: float = 1.101,
    stop: float = 1.095,
    target: float = 1.11,
    created_at: datetime = NOW,
    live_fill: float | None = None,
) -> MarketAnalysis:
    if macd is None:
        macd = "bullish" if decision == Decision.BUY else "bearish"
    midpoint = (entry_low + entry_high) / 2
    setup_atr = abs(midpoint - stop) / stop_atr
    review_context = {
        "trend_alignment_score": 90,
        "trend_dominant_weight": dominant,
        "trend_opposing_weight": opposing,
        "technical_evidence": {
            "adx_slope": .8,
            "indicators": (
                {"name": "Bollinger20x2", "value": bb, "direction": "neutral"},
                {"name": "RSI14", "value": rsi, "direction": "neutral"},
                {"name": "MACD", "value": .2, "direction": macd},
            ),
        },
    }
    if live_fill is not None:
        review_context["live_execution"] = {"fill_price": live_fill}
    risk = abs(midpoint - stop)
    reward = abs(target - midpoint)
    return MarketAnalysis(
        symbol,
        created_at,
        decision,
        confidence,
        regime,
        ConfidenceBreakdown(70, 50, 50, 70, 80, 80, 75, 70, 65, 65),
        "strict candidate",
        trade_idea=TradeIdea(
            entry_low,
            entry_high,
            stop,
            (target,),
            "manual risk",
            reference_price=midpoint,
            reference_price_source="M5 kapanmış mum",
            setup_atr=setup_atr,
        ),
        setup_quality=SetupQuality.A,
        trade_plan_validation=TradePlanValidation(
            True,
            midpoint,
            "M5 kapanmış mum",
            setup_atr,
            risk,
            stop_atr,
            risk / midpoint * 100,
            1.5,
            (reward / risk,),
        ),
        review_context=review_context,
    )


def _codes(assessment) -> set[str]:
    return {item.split(":", 1)[0] for item in assessment.blockers}


def test_recent_losing_pattern_guards_are_deterministic():
    assert assess_signal_safety(_analysis()).passed
    assert "CHASE_BOLLINGER" in _codes(assess_signal_safety(
        _analysis(symbol="GBP/CHF", bb=.96)
    ))
    aud_nzd = assess_signal_safety(_analysis(
        symbol="AUD/NZD", confidence=63, regime=MarketRegime.BREAKOUT,
        dominant=30, opposing=25, bb=1.14, rsi=69.3,
    ))
    assert {"LOW_CONFIDENCE", "MTF_CONFLICT", "CHASE_BOLLINGER"} <= _codes(aud_nzd)
    assert "STOP_TOO_TIGHT" in _codes(assess_signal_safety(
        _analysis(symbol="GBP/NZD", decision=Decision.SELL, stop_atr=.81,
                  entry_low=2.2817, entry_high=2.2819, stop=2.283,
                  target=2.279)
    ))
    nas = assess_signal_safety(_analysis(
        symbol="NAS100", decision=Decision.SELL, confidence=61,
        regime=MarketRegime.WEAK_TREND, dominant=25, opposing=25,
        macd="bullish", entry_low=29283, entry_high=29288,
        stop=29334, target=29149, stop_atr=1.11,
    ))
    assert {"LOW_CONFIDENCE", "MTF_CONFLICT", "REGIME_NOT_STRICT", "MOMENTUM_CONFLICT"} <= _codes(nas)
    assert {"REGIME_NOT_STRICT", "STOP_TOO_TIGHT"} <= _codes(assess_signal_safety(
        _analysis(symbol="USD/NOK", decision=Decision.SELL,
                  regime=MarketRegime.WEAK_TREND, stop_atr=.81,
                  entry_low=9.296, entry_high=9.297, stop=9.305,
                  target=9.282)
    ))


def test_controlled_index_micro_plan_routes_tight_structural_stop_to_ai():
    analysis = _analysis(
        symbol="GER40", confidence=75, dominant=95, opposing=0,
        stop_atr=.52, entry_low=26_333.70, entry_high=26_333.80,
        stop=26_316.03, target=26_365.62,
    )
    context = dict(analysis.review_context)
    context.update({
        "target_micro_zone_bypass_used": True,
        "target_micro_zone_selected_source": "M15 Pivot direnç / direnç",
        "decision_soft_penalties": ("TARGET_MICRO_ZONE_BYPASS_AI_REVIEW",),
    })
    analysis = replace(analysis, review_context=context)
    assessment = assess_signal_safety(analysis)

    assert assessment.passed
    assert assessment.requires_ai_review
    assert assessment.metrics["controlled_index_micro_path"] is True
    assert assessment.metrics["minimum_stop_atr"] == .50
    assert {
        "TARGET_MICRO_ZONE_BYPASS", "CONTROLLED_INDEX_MICRO_PLAN",
    } <= _codes(assessment)


def test_live_ig_gate_uses_side_specific_fill_and_fails_closed():
    analysis = _analysis()
    good = ExecutionQuality(
        100, True, True, (), 1.1001, "IG canlı bid/ask", 1.1000, 1.1002,
        1.82, "IG", .0002, NOW - timedelta(seconds=2), None, True, False,
        "TRADEABLE",
    )
    result = assess_live_execution(analysis, good, now=NOW)
    assert result.passed
    assert result.fill_price == 1.1002
    assert result.actual_rr is not None and result.actual_rr > 1.5

    unknown_delay = ExecutionQuality(
        100, True, True, (), 1.1001, "IG canlı bid/ask", 1.1000, 1.1002,
        1.82, "IG", .0002, NOW, None, True, None, "TRADEABLE",
    )
    assert "IG_DELAY_STATUS_UNKNOWN" in _codes(
        assess_live_execution(analysis, unknown_delay, now=NOW)
    )

    missed = ExecutionQuality(
        100, True, True, (), 1.1021, "IG canlı bid/ask", 1.1020, 1.1022,
        1.82, "IG", .0002, NOW, None, True, False, "TRADEABLE",
    )
    assert "ENTRY_ZONE_MISSED" in _codes(assess_live_execution(analysis, missed, now=NOW))


def test_ig_rest_quote_exposes_delay_and_tradeable_status():
    provider = object.__new__(IGMarketDataProvider)
    provider.stream = SimpleNamespace(
        dealing_status=lambda _symbol: None,
        reference=lambda _symbol, now=None: None,
    )
    provider.discover_market = lambda _symbol: IGMarket(
        "EUR/USD", "EUR/USD", "CS.D.EURUSD.CFD.IP", "EURUSD",
    )
    provider.discovery_failure_reason = lambda _symbol: None
    provider._request = lambda *_args, **_kwargs: {
        "snapshot": {
            "bid": 1.1, "ask": 1.1002, "marketStatus": "TRADEABLE",
            "delayTime": 0,
            "updateTimestampUTC": NOW.timestamp(),
        },
        "instrument": {},
    }
    snapshot = _snapshot("EUR/USD", NOW, (_candle(NOW - timedelta(minutes=5), 1.1),))
    quality = provider.execution_quality(snapshot, allow_http=True)
    assert quality.delayed_price is False
    assert quality.market_open is True
    assert quality.dealing_flag == "TRADEABLE"


def test_ig_discovery_prefers_plain_crypto_currency_over_structured_products():
    markets = (
        {
            "instrumentName": "Bitcoin USD Knockout",
            "epic": "KO.BITCOIN",
            "instrumentType": "KNOCKOUTS_CURRENCIES",
            "expiry": "DFB",
        },
        {
            "instrumentName": "Bitcoin USD",
            "epic": "CS.D.BITCOIN.CFD.IP",
            "instrumentType": "CURRENCIES",
            "expiry": "DFB",
        },
    )
    selected = _select_market("BTC/USD", "Bitcoin", markets)
    assert selected is not None and selected["epic"] == "CS.D.BITCOIN.CFD.IP"


def test_stale_native_m15_is_repaired_only_from_fresh_exact_m5():
    expected = _expected_latest_completed_candle("EUR/USD", Timeframe.M15, NOW)
    assert expected is not None
    source_end = expected + timedelta(minutes=10)
    source = tuple(
        _candle(source_end - timedelta(minutes=5 * (782 - index)), 1.1 + index / 100000)
        for index in range(783)
    )
    native = (_candle(expected - timedelta(minutes=15), 1.09),)

    class Yahoo:
        minimum_refresh_seconds = None

        def get_completed_candles(self, _symbol, timeframe, _limit, **kwargs):
            assert timeframe == Timeframe.M5
            self.minimum_refresh_seconds = kwargs["minimum_refresh_seconds"]
            return source

    router = object.__new__(HybridMarketDataProvider)
    router.yfinance = Yahoo()
    router._derived_series = {}
    # Freeze the provider-router clock without requiring pytest monkeypatch.
    import market_analyst.provider_router as provider_router
    original_datetime = provider_router._market_data.datetime

    class Clock:
        @classmethod
        def now(cls, _tz=None):
            return NOW

    provider_router._market_data.datetime = Clock
    try:
        repaired, changed = router._repair_stale_yfinance_m15(
            "EUR/USD", native, 260, minimum_refresh_seconds=1800,
        )
    finally:
        provider_router._market_data.datetime = original_datetime
    assert changed
    assert repaired[-1].timestamp == expected
    assert router.yfinance.minimum_refresh_seconds == 300
    assert router._derived_series[("EUR/USD", Timeframe.M15)] == repaired


def test_no_ai_mode_processes_all_strict_candidates_without_reviewer_calls():
    class Bomb:
        calls = 0

        def review_candidate(self, _analysis):
            self.calls += 1
            raise AssertionError("OpenAI reviewer must stay off")

        def should_research(self, _analysis):
            self.calls += 1
            raise AssertionError("Web researcher must stay off")

    class Memory:
        def __init__(self):
            self.recorded = []

        def consecutive_realized_losses(self):
            return 0

        def record(self, analysis):
            self.recorded.append(analysis)
            return f"id-{len(self.recorded)}"

        def register_pending_signal(self, _analysis_id, _analysis):
            return None

    class Cooldown:
        @staticmethod
        def status(_symbol, now=None):
            return SimpleNamespace(allowed=True, remaining_seconds=0, last_direction=None)

    reviewer = Bomb()
    researcher = Bomb()
    memory = Memory()
    pending = [
        {
            "profile": SimpleNamespace(symbol=symbol),
            "analysis": _analysis(symbol=symbol),
            "news_macro": SimpleNamespace(narrative="deterministic"),
            "now": NOW,
            "snapshot": None,
        }
        for symbol in ("EUR/USD", "GBP/USD")
    ]
    counts = defaultdict(int)
    pipeline = _finalize_pending_analyses(
        pending,
        reviewer=reviewer,
        researcher=researcher,
        ai_required=False,
        web_required=False,
        memory=memory,
        cooldown=Cooldown(),
        counts=counts,
        quality_counts={"A+": 0, "A": 0, "B": 0},
        ai_enabled=False,
        live_execution_required=False,
    )
    assert reviewer.calls == researcher.calls == 0
    assert pipeline["deterministic_strict"] == 2
    assert len(memory.recorded) == 2


def test_outcomes_require_entry_and_ignore_pre_activation_price_action():
    with TemporaryDirectory() as directory:
        memory = AnalysisMemory(Path(directory) / "memory.sqlite3")
        analysis = _analysis(
            symbol="NAS100", entry_low=100, entry_high=101, stop=98,
            target=104, stop_atr=1.4, created_at=NOW,
        )
        analysis_id = memory.record(analysis)
        memory.register_pending_signal(analysis_id, analysis)
        candles = (
            _candle(NOW + timedelta(minutes=5), 98.5, high=99.5, low=97.0),
            _candle(NOW + timedelta(minutes=10), 100.5, high=101.0, low=100.0),
            _candle(NOW + timedelta(minutes=15), 101.5, high=102.0, low=100.5),
            _candle(NOW + timedelta(minutes=55), 101.0, high=102.5, low=100.0),
            _candle(NOW + timedelta(hours=3), 101.0, high=102.5, low=100.0),
        )
        snapshot = _snapshot("NAS100", NOW + timedelta(hours=4, minutes=5), candles)
        _update_pending_signals(memory, "NAS100", snapshot, NOW + timedelta(hours=4, minutes=5))
        with sqlite3.connect(memory.database_path) as connection:
            outcomes = dict(connection.execute(
                "SELECT horizon,outcome FROM signal_snapshots WHERE analysis_id=?",
                (analysis_id,),
            ))
            realized = connection.execute(
                "SELECT outcome FROM analyses WHERE id=?", (analysis_id,),
            ).fetchone()[0]
        assert outcomes["4h"] == "UNRESOLVED"
        assert realized is None


def test_same_candle_tp_and_sl_is_ambiguous_not_a_win():
    with TemporaryDirectory() as directory:
        memory = AnalysisMemory(Path(directory) / "memory.sqlite3")
        analysis = _analysis(
            symbol="NAS100", entry_low=100, entry_high=101, stop=98,
            target=104, stop_atr=1.4, created_at=NOW,
        )
        analysis_id = memory.record(analysis)
        memory.register_pending_signal(analysis_id, analysis)
        candles = (
            _candle(NOW + timedelta(minutes=5), 100.5, high=105, low=97),
            _candle(NOW + timedelta(hours=3), 101, high=102, low=100),
        )
        _update_pending_signals(
            memory,
            "NAS100",
            _snapshot("NAS100", NOW + timedelta(hours=4, minutes=5), candles),
            NOW + timedelta(hours=4, minutes=5),
        )
        with sqlite3.connect(memory.database_path) as connection:
            outcome = connection.execute(
                "SELECT outcome FROM signal_snapshots WHERE analysis_id=? AND horizon='4h'",
                (analysis_id,),
            ).fetchone()[0]
            realized = connection.execute(
                "SELECT outcome FROM analyses WHERE id=?", (analysis_id,),
            ).fetchone()[0]
        assert outcome == "AMBIGUOUS"
        assert realized is None


def test_loss_streak_guard_expires_instead_of_locking_forever():
    with TemporaryDirectory() as directory:
        memory = AnalysisMemory(Path(directory) / "memory.sqlite3")
        for index, symbol in enumerate(("EUR/USD", "GBP/USD", "AUD/USD")):
            analysis = _analysis(symbol=symbol, created_at=NOW + timedelta(minutes=index))
            analysis_id = memory.record(analysis)
            memory.record_signal_snapshot(
                analysis_id,
                "4h",
                price=analysis.trade_idea.invalidation,
                max_favorable_excursion=0,
                max_adverse_excursion=1,
                tp1_hit=False,
                tp2_hit=False,
                sl_hit=True,
                outcome="LOSS",
            )
        evaluated = datetime.now(UTC)
        assert memory.consecutive_realized_losses(now=evaluated + timedelta(hours=1)) == 3
        assert memory.consecutive_realized_losses(now=evaluated + timedelta(hours=13)) == 0


def _candle(
    timestamp: datetime,
    close: float,
    *,
    high: float | None = None,
    low: float | None = None,
) -> Candle:
    high = high if high is not None else close + .001
    low = low if low is not None else close - .001
    return Candle(timestamp, close, high, low, close)


def _snapshot(symbol: str, fetched_at: datetime, candles: tuple[Candle, ...]) -> MultiTimeframeData:
    return MultiTimeframeData(
        symbol,
        {Timeframe.M5: CandleSeries(symbol, Timeframe.M5, candles, "test", fetched_at)},
        fetched_at,
    )
