"""Regressions for persisted commodity M5 and controlled signal availability."""

from __future__ import annotations

import logging
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from market_analyst.app import (
    _candidate_blocker, _log_signal_gate_audit, _log_signal_starvation_audit,
)
from market_analyst.assets import ALL_TIMEFRAMES, get_asset_profile
from market_analyst.context import ContextAssessment
from market_analyst.decision import (
    ConfirmationTier, ExecutionQuality, TrendPath, assess_trend_path, decide,
)
from market_analyst.ig_provider import IGMarketDataProvider
from market_analyst.market_data import MarketDataUnavailable
from market_analyst.market_regime import RegimeAssessment
from market_analyst.market_structure import LiquiditySweep, MarketStructureAnalysis, StructureBias
from market_analyst.models import Candle, Decision, MarketRegime, PriceZone, SetupQuality, Timeframe, WaitSeverity
from market_analyst.multi_timeframe import AlignmentState, MultiTimeframeTrend, TimeframeTrend, TrendDirection
from market_analyst.news_macro import NewsMacroContext
from market_analyst.price_action import PriceActionAssessment, PriceActionSignal
from market_analyst.provider_router import HybridMarketDataProvider
from market_analyst.runner import build_provider_snapshot
from market_analyst.signal_safety import assess_signal_safety
from market_analyst.technical_evidence import AdxState, EvidenceDirection, TechnicalAssessment
from market_analyst.yfinance_provider import YFinanceProvider


def _latest_completed(timeframe: Timeframe, *, lag: int = 0) -> datetime:
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    seconds = YFinanceProvider.SECONDS[timeframe]
    if timeframe == Timeframe.WEEKLY:
        current = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0)
        return current - timedelta(seconds=seconds * (1 + lag))
    if timeframe == Timeframe.DAILY:
        # Synthetic fixtures model completed bars; they are intentionally
        # independent of the weekday on which pytest happens to run.
        return now.replace(hour=0, minute=0) - timedelta(days=1 + lag)
    boundary = (int(now.timestamp()) // seconds) * seconds
    return datetime.fromtimestamp(boundary - seconds * (1 + lag), UTC)


def _candles(timeframe: Timeframe, count: int, *, lag: int = 0, base: float = 100.0):
    step = timedelta(seconds=YFinanceProvider.SECONDS[timeframe])
    latest = _latest_completed(timeframe, lag=lag)
    return tuple(
        Candle(
            latest - step * (count - index - 1),
            base + index * 0.01,
            base + index * 0.01 + 0.2,
            base + index * 0.01 - 0.2,
            base + index * 0.01 + 0.05,
            10,
        )
        for index in range(count)
    )


class _UnavailableTD:
    def __init__(self, *, restricted=()) -> None:
        self.calls = []
        self.restricted = set(restricted)

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        if symbol in self.restricted:
            raise MarketDataUnavailable("TWELVEDATA_PLAN_RESTRICTION")
        raise MarketDataUnavailable("TWELVEDATA_UNAVAILABLE")

    def plan_restriction_active(self, symbol):
        return symbol in self.restricted

    def log_plan_restriction_skip(self, *_args):
        return None


class _HistoryYahoo:
    def __init__(self, *, fail_m5: bool = False) -> None:
        self.calls = []
        self.fail_m5 = fail_m5

    def get_completed_candles(self, symbol, timeframe, limit, **_kwargs):
        self.calls.append((symbol, timeframe, limit))
        if self.fail_m5 and timeframe == Timeframe.M5:
            raise MarketDataUnavailable("YFINANCE_M5_UNAVAILABLE")
        return _candles(timeframe, limit, base=150.0)


@pytest.mark.parametrize("symbol", ("WTI", "BRENT", "NATGAS"))
def test_valid_persisted_ig_m5_is_selected_and_full_commodity_is_usable(
    symbol, monkeypatch, caplog,
):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("IG_API_KEY", raising=False)
    monkeypatch.delenv("IG_IDENTIFIER", raising=False)
    monkeypatch.delenv("IG_PASSWORD", raising=False)
    with TemporaryDirectory() as directory:
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db")
        persisted = _candles(Timeframe.M5, 600, base=70.0)
        assert ig.candle_store.upsert(symbol, Timeframe.M5, persisted, source="IG_STREAM") == 600
        ig._historical_circuit_until = time.monotonic() + 3600
        ig._historical_circuit_reason = "ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED"

        # A delayed PRICE quote remains unusable, but it cannot invalidate the
        # separately completed and persisted CHART candle family.
        health = ig.stream._health[symbol]
        health.price_connected = True
        health.delayed_price = True
        health.dealing_flag = "DEAL"
        health.last_price_at = datetime.now(UTC)
        health.last_bid = 99.9
        health.last_offer = 100.1
        health.last_mid = 100.0
        assert ig.stream.reference(symbol) is None

        yahoo = _HistoryYahoo()
        router = HybridMarketDataProvider(_UnavailableTD(), yahoo, ig)
        router.begin_scan(f"persisted-{symbol}")
        with caplog.at_level(logging.INFO):
            direct = router.get_completed_candles(symbol, "5m", 260)
            snapshot = build_provider_snapshot(symbol, router)
        status = next(item for item in router.commodity_data_status() if item["symbol"] == symbol)
        m5 = status["timeframes"][Timeframe.M5]

        selected = snapshot.get(Timeframe.M5).candles
        assert len(direct) == 260
        assert direct[-1].timestamp == selected[-1].timestamp
        expected = persisted[-len(selected):]
        assert [
            (item.timestamp, item.open, item.high, item.low, item.close)
            for item in selected
        ] == [
            (item.timestamp, item.open, item.high, item.low, item.close)
            for item in expected
        ]
        assert m5["provider"] == "ig"
        assert m5["source_timeframe"] == Timeframe.M5
        assert m5["resampled"] is False
        assert m5["fresh"] is True and m5["usable"] is True
        assert status["usable_for_analysis"] is True
        assert not any(call[1] == Timeframe.M5 for call in yahoo.calls)
        assert "COMMODITY_M5_SELECTION" in caplog.text
        assert "reason=PERSISTED_IG_M5" in caplog.text
        assert f"COMMODITY_M5_CANDIDATE | symbol={symbol}" in caplog.text
        assert status["readiness_reason"] == "READY"


def test_stale_persisted_ig_m5_is_not_promoted_when_no_valid_fallback(monkeypatch):
    # Exercise open-session staleness regardless of the real weekday.
    monkeypatch.setattr("market_analyst.provider_router._yahoo_market_is_open", lambda *_: True)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with TemporaryDirectory() as directory:
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db")
        ig.candle_store.upsert(
            "WTI", Timeframe.M5, _candles(Timeframe.M5, 300, lag=8),
            source="IG_STREAM",
        )
        router = HybridMarketDataProvider(
            _UnavailableTD(), _HistoryYahoo(fail_m5=True), ig,
        )
        router.begin_scan("stale-wti")
        with pytest.raises(MarketDataUnavailable):
            router.get_completed_candles(
                "WTI", Timeframe.M5, 260, minimum_refresh_seconds=600,
            )
        status = next(item for item in router.commodity_data_status() if item["symbol"] == "WTI")
        assert status["timeframes"][Timeframe.M5]["usable"] is False


def test_persisted_m5_marked_completed_but_still_current_is_rejected(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with TemporaryDirectory() as directory:
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db")
        values = list(_candles(Timeframe.M5, 260))
        current_open = datetime.fromtimestamp(
            (int(datetime.now(UTC).timestamp()) // 300) * 300, UTC,
        )
        latest = values[-1]
        values[-1] = Candle(
            current_open, latest.open, latest.high, latest.low, latest.close,
        )
        ig.candle_store.upsert(
            "WTI", Timeframe.M5, values, source="IG_STREAM", completed=True,
        )
        router = HybridMarketDataProvider(
            _UnavailableTD(), _HistoryYahoo(fail_m5=True), ig,
        )
        router.begin_scan("incomplete-wti")
        with pytest.raises(MarketDataUnavailable):
            router.get_completed_candles("WTI", Timeframe.M5, 260)
        status = next(item for item in router.commodity_data_status() if item["symbol"] == "WTI")
        assert status["timeframes"][Timeframe.M5]["usable"] is False


def _trend(
    symbol: str, direction: TrendDirection, *,
    m15: TrendDirection | None = None, m5: TrendDirection | None = None,
) -> MultiTimeframeTrend:
    values = {
        Timeframe.WEEKLY: direction,
        Timeframe.DAILY: direction,
        Timeframe.H4: direction,
        Timeframe.H1: direction,
        Timeframe.M15: m15 or direction,
        Timeframe.M5: m5 or direction,
    }
    opposite_present = any(
        value in {TrendDirection.BULLISH, TrendDirection.BEARISH}
        and value != direction for value in values.values()
    )
    state = (
        AlignmentState.MIXED if opposite_present
        else AlignmentState.ALIGNED_BULLISH
        if direction == TrendDirection.BULLISH
        else AlignmentState.ALIGNED_BEARISH
    )
    return MultiTimeframeTrend(
        symbol, state, direction, 90,
        {
            timeframe: TimeframeTrend(
                timeframe, value, 80, 100.0, 101.0, 99.0, "fixture",
            )
            for timeframe, value in values.items()
        },
        ("fixture",),
    )


def _structure(direction: TrendDirection) -> MarketStructureAnalysis:
    bullish = direction == TrendDirection.BULLISH
    zones = (
        PriceZone("support", 94.0 if not bullish else 98.8, 96.0 if not bullish else 99.3, Timeframe.M15, "support", 85, "fixture"),
        PriceZone("resistance", 100.7 if not bullish else 104.0, 101.2 if not bullish else 106.0, Timeframe.M15, "resistance", 85, "fixture"),
    )
    return MarketStructureAnalysis(
        Timeframe.H1,
        StructureBias.BULLISH if bullish else StructureBias.BEARISH,
        (), (), zones, LiquiditySweep.NONE, ("fixture",),
    )


def _technical(direction: TrendDirection, *, adx: float = 35.0) -> TechnicalAssessment:
    bullish = direction == TrendDirection.BULLISH
    return TechnicalAssessment(
        (), 75 if bullish else 5, 5 if bullish else 75, 80,
        1.0, 1.0, adx, adx - 5, 5 / 3,
        AdxState.STRONG_RISING, ("fixture",),
    )


def _price_action(
    direction: TrendDirection | None, *, neutral: bool = False,
) -> PriceActionAssessment:
    if neutral:
        return PriceActionAssessment((), 0, 0, 0, "unknown", ("neutral",))
    evidence = EvidenceDirection.BULLISH if direction == TrendDirection.BULLISH else EvidenceDirection.BEARISH
    bullish = 85 if evidence == EvidenceDirection.BULLISH else 0
    bearish = 85 if evidence == EvidenceDirection.BEARISH else 0
    return PriceActionAssessment(
        (PriceActionSignal("displacement", evidence, 85, "fixture"),),
        bullish, bearish, 85, "discount" if bullish else "premium", ("fixture",),
    )


def _decide_fixture(
    symbol: str, direction: TrendDirection, *,
    trend: MultiTimeframeTrend | None = None,
    technical: TechnicalAssessment | None = None,
    price_action: PriceActionAssessment | None = None,
    execution_score: int = 90,
    execution_fresh: bool = True,
    regime: MarketRegime = MarketRegime.STRONG_TREND,
    news_macro: NewsMacroContext | None = None,
):
    return decide(
        symbol=symbol, created_at=datetime(2026, 8, 21, 12, tzinfo=UTC),
        price=100.0, trend=trend or _trend(symbol, direction),
        structure=_structure(direction),
        regime=RegimeAssessment(regime, 85, ("fixture",)),
        context=ContextAssessment(50, 50, (), (), (), ()),
        execution=ExecutionQuality(execution_score, True, execution_fresh),
        technical=technical,
        price_action=price_action,
        setup_atr=1.0,
        news_macro=news_macro,
    )


def test_neutral_lower_timeframes_are_not_opposition_but_true_opposition_blocks():
    neutral = _trend(
        "EUR/USD", TrendDirection.BULLISH,
        m15=TrendDirection.NEUTRAL, m5=TrendDirection.NEUTRAL,
    )
    neutral_path = assess_trend_path(neutral, TrendDirection.BULLISH)
    assert neutral_path.opposing_weight == 0
    assert neutral_path.path != TrendPath.BLOCK

    opposing = _trend(
        "EUR/USD", TrendDirection.BULLISH,
        m15=TrendDirection.BEARISH, m5=TrendDirection.BEARISH,
    )
    opposing_path = assess_trend_path(opposing, TrendDirection.BULLISH)
    assert opposing_path.opposing_weight > 0
    assert opposing_path.path == TrendPath.BLOCK


def test_normal_confirmation_is_actionable_and_true_lack_still_waits():
    normal = _decide_fixture(
        "EUR/USD", TrendDirection.BULLISH,
        price_action=_price_action(TrendDirection.BULLISH),
        regime=MarketRegime.WEAK_TREND,
    )
    lacking = _decide_fixture(
        "EUR/USD", TrendDirection.BULLISH,
        price_action=_price_action(None, neutral=True),
        execution_score=45,
        regime=MarketRegime.WEAK_TREND,
    )
    assert (normal.decision, normal.setup_quality) == (Decision.BUY, SetupQuality.A)
    assert normal.review_context["confirmation_tier"] == "NORMAL_CONFIRMATION"
    assert (lacking.decision, lacking.setup_quality) == (Decision.WAIT, SetupQuality.B)
    assert lacking.review_context["confirmation_tier"] == "INSUFFICIENT_CONFIRMATION"


def test_price_action_only_hard_blocks_explicit_strong_opposition():
    neutral = _decide_fixture(
        "EUR/USD", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(None, neutral=True),
    )
    contrary = _decide_fixture(
        "EUR/USD", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BEARISH),
    )
    assert neutral.decision == Decision.BUY
    assert "SECONDARY_CONFIRMATION_WEAK" in neutral.review_context["decision_soft_penalties"]
    assert contrary.decision == Decision.WAIT
    assert contrary.wait_severity == WaitSeverity.HARD_BLOCK
    assert contrary.review_context["decision_gate_audit"]["price_action"] == "BLOCK"


def test_isolated_rejection_wick_uses_controlled_ai_path_but_structure_stays_hard():
    isolated_wick = PriceActionAssessment(
        (
            PriceActionSignal(
                "rejection_wick", EvidenceDirection.BEARISH, 65, "fixture",
            ),
            PriceActionSignal(
                "corrective_move", EvidenceDirection.BULLISH, 80, "fixture",
            ),
        ),
        33, 40, 40, "discount", ("fixture",),
    )
    rescued = _decide_fixture(
        "EUR/SEK", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH, adx=35),
        price_action=isolated_wick,
    )
    safety = assess_signal_safety(rescued)

    assert rescued.decision == Decision.BUY
    assert rescued.setup_quality == SetupQuality.A
    assert rescued.review_context["price_action_rejection_ai_path"] is True
    assert "PRICE_ACTION_REJECTION_AI_REVIEW" in (
        rescued.review_context["decision_soft_penalties"]
    )
    assert safety.passed
    assert safety.requires_ai_review
    assert any(
        item.startswith("PRICE_ACTION_REJECTION_CONFLICT:")
        for item in safety.soft_flags
    )

    structural = _decide_fixture(
        "EUR/SEK", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH, adx=35),
        price_action=_price_action(TrendDirection.BEARISH),
    )
    assert structural.decision == Decision.WAIT
    assert structural.wait_severity == WaitSeverity.HARD_BLOCK


def test_weak_opposing_aggregate_without_signal_is_soft_not_contradiction():
    mixed_but_unconfirmed = PriceActionAssessment(
        (), 10, 35, 35, "unknown", ("weak mixed scores",),
    )
    result = _decide_fixture(
        "EUR/USD", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=mixed_but_unconfirmed,
    )
    assert result.decision == Decision.BUY
    assert result.setup_quality == SetupQuality.A_PLUS
    assert result.review_context["price_action_contradiction"] is False
    assert "SECONDARY_CONFIRMATION_WEAK" in result.review_context["decision_soft_penalties"]


def test_execution_weak_is_soft_but_unsafe_execution_remains_hard():
    weak = _decide_fixture(
        "GBP/USD", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BULLISH),
        execution_score=45,
    )
    strong = _decide_fixture(
        "GBP/USD", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BULLISH),
        execution_score=90,
    )
    unsafe = _decide_fixture(
        "GBP/USD", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BULLISH),
        execution_score=20,
    )
    assert weak.decision == Decision.BUY
    assert "EXECUTION_WEAK" in weak.review_context["decision_soft_penalties"]
    assert weak.review_context["execution_tier"] == "EXECUTION_WEAK"
    assert weak.confidence < strong.confidence
    assert unsafe.decision == Decision.NO_TRADE
    assert unsafe.wait_severity == WaitSeverity.HARD_BLOCK
    assert unsafe.review_context["execution_tier"] == "EXECUTION_BLOCK"


def test_news_narrative_wait_word_is_ai_caution_not_machine_hard_block():
    news = NewsMacroContext(
        "NAS100", True, (), (), (), (), None,
        (
            "Haber/makro kanıtlar yükselişi destekliyor ancak fiyat uzadı; "
            "yeni BUY kovalamak yerine beklemek daha uygun."
        ),
        (),
    )
    result = _decide_fixture(
        "NAS100", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH, adx=60),
        price_action=_price_action(TrendDirection.BULLISH),
        regime=MarketRegime.BREAKOUT,
        news_macro=news,
    )

    assert result.decision == Decision.BUY
    assert result.setup_quality == SetupQuality.A_PLUS
    assert result.review_context["news_macro_timing_caution"] is True
    assert "NEWS_MACRO_TIMING_CAUTION_AI_REVIEW" in (
        result.review_context["decision_soft_penalties"]
    )


@pytest.mark.parametrize(
    ("symbol", "direction", "m15", "m5", "expected_decision"),
    (
        ("EUR/USD", TrendDirection.BULLISH, None, None, Decision.BUY),
        ("USD/JPY", TrendDirection.BEARISH, None, None, Decision.SELL),
        ("GBP/USD", TrendDirection.BULLISH, TrendDirection.NEUTRAL, TrendDirection.BEARISH, Decision.BUY),
        ("WTI", TrendDirection.BULLISH, None, None, Decision.BUY),
    ),
)
def test_legitimate_strong_setups_reach_real_actionable_pipeline(
    symbol, direction, m15, m5, expected_decision,
):
    trend = _trend(symbol, direction, m15=m15, m5=m5)
    result = _decide_fixture(
        symbol, direction, trend=trend,
        technical=_technical(direction),
        price_action=_price_action(direction),
    )
    assert result.decision == expected_decision
    assert result.setup_quality == SetupQuality.A_PLUS
    assert result.trade_plan_validation is not None
    assert result.trade_plan_validation.is_valid is True
    assert result.review_context["decision_gate_audit"]["quality"] == "PASS"
    if m5 is not None and m5 != direction:
        assert result.review_context["trend_path"] == "PULLBACK_CONTINUATION"


def test_starvation_telemetry_reports_real_gate_and_soft_counts(caplog):
    strong = _decide_fixture(
        "EUR/USD", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BULLISH),
    )
    weak_execution = _decide_fixture(
        "GBP/USD", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BULLISH),
        execution_score=45,
    )
    pending = [
        {
            "raw_direction": "BUY", "analysis": result,
            "gate_audit": result.review_context["decision_gate_audit"],
        }
        for result in (strong, weak_execution)
    ]
    with caplog.at_level(logging.INFO):
        _log_signal_starvation_audit(pending, {})
    assert "SIGNAL_STARVATION_AUDIT | raw_directional=2" in caplog.text
    assert "soft_penalized=1" in caplog.text
    assert "actionable=2" in caplog.text
    assert "TOP_HARD_BLOCKERS" in caplog.text
    assert "TOP_SOFT_PENALTIES | EXECUTION_WEAK:1" in caplog.text


@pytest.mark.parametrize(
    ("symbol", "direction", "decision"),
    (
        ("NZD/JPY", TrendDirection.BULLISH, Decision.BUY),
        ("USD/CAD", TrendDirection.BEARISH, Decision.SELL),
    ),
)
def test_real_directional_fixtures_have_explicit_confirmation_tier(
    symbol, direction, decision,
):
    result = _decide_fixture(
        symbol, direction,
        technical=_technical(direction), price_action=_price_action(direction),
    )
    assert result.decision == decision
    assert result.review_context["confirmation_tier"] in {
        ConfirmationTier.STRONG_CONFIRMATION.value,
        ConfirmationTier.NORMAL_CONFIRMATION.value,
    }
    assert result.review_context["confirmation_data_available"] is True


def test_neutral_m5_is_absence_not_confirmation_contradiction():
    trend = _trend(
        "EUR/JPY", TrendDirection.BULLISH, m5=TrendDirection.NEUTRAL,
    )
    result = _decide_fixture(
        "EUR/JPY", TrendDirection.BULLISH, trend=trend,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(None, neutral=True),
    )
    assert result.review_context["confirmation_tier"] != "unknown"
    assert result.review_context["confirmation_contradictions"] == 0
    assert "PRICE_ACTION_CONTRADICTION" not in result.review_context["confirmation_signals"]


def test_true_opposite_displacement_is_recorded_and_blocks_existing_gate():
    result = _decide_fixture(
        "NZD/JPY", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BEARISH),
    )
    assert result.decision == Decision.WAIT
    assert result.wait_severity == WaitSeverity.HARD_BLOCK
    assert result.review_context["confirmation_contradictions"] == 1
    assert "PRICE_ACTION_CONTRADICTION" in result.review_context["confirmation_signals"]


def test_no_independent_evidence_and_unavailable_data_are_distinct():
    insufficient = _decide_fixture(
        "EUR/USD", TrendDirection.BULLISH, technical=None,
        price_action=_price_action(None, neutral=True), execution_score=45,
        regime=MarketRegime.WEAK_TREND,
    )
    unavailable_technical = replace(
        _technical(TrendDirection.BULLISH), quality_score=0,
    )
    unavailable = _decide_fixture(
        "EUR/USD", TrendDirection.BULLISH,
        technical=unavailable_technical,
        price_action=_price_action(None, neutral=True),
    )
    assert insufficient.review_context["confirmation_tier"] == (
        ConfirmationTier.INSUFFICIENT_CONFIRMATION.value
    )
    assert insufficient.review_context["confirmation_data_available"] is True
    assert unavailable.review_context["confirmation_tier"] == (
        ConfirmationTier.CONFIRMATION_DATA_UNAVAILABLE.value
    )
    assert unavailable.review_context["confirmation_data_available"] is False


def test_confirmation_audit_is_explicit_and_never_unknown(caplog):
    result = _decide_fixture(
        "NZD/JPY", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BULLISH),
    )
    with caplog.at_level(logging.INFO):
        _log_signal_gate_audit(
            result, "BUY", {"reason": "GATE_PASSED"},
            result.review_context["decision_gate_audit"],
            ExecutionQuality(90, True, True),
        )
    assert "CONFIRMATION_EVIDENCE | symbol=NZD/JPY | direction=BUY" in caplog.text
    assert "gate=CONFIRMATION" in caplog.text
    assert "tier=unknown" not in caplog.text
    assert "REGIME_GATE_AUDIT | symbol=NZD/JPY | direction=BUY" in caplog.text
    assert "result=PASS | reason=REGIME_COMPATIBLE" in caplog.text


def test_normal_and_strong_confirmation_pass_compatible_regime_gate():
    normal = _decide_fixture(
        "USD/CAD", TrendDirection.BEARISH,
        price_action=_price_action(TrendDirection.BEARISH),
        regime=MarketRegime.WEAK_TREND,
    )
    strong = _decide_fixture(
        "GBP/JPY", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BULLISH),
        regime=MarketRegime.STRONG_TREND,
    )
    assert normal.review_context["confirmation_tier"] == "NORMAL_CONFIRMATION"
    assert strong.review_context["confirmation_tier"] == "STRONG_CONFIRMATION"
    assert normal.review_context["regime_gate_result"] == "PASS"
    assert strong.review_context["regime_gate_result"] == "PASS"
    assert normal.decision == Decision.SELL
    assert strong.decision == Decision.BUY


def test_compression_no_longer_duplicates_confirmation_veto():
    result = _decide_fixture(
        "ETH/USD", TrendDirection.BULLISH,
        technical=_technical(TrendDirection.BULLISH),
        price_action=_price_action(TrendDirection.BULLISH),
        regime=MarketRegime.COMPRESSION,
    )
    assert result.review_context["confirmation_tier"] == "NORMAL_CONFIRMATION"
    assert result.review_context["regime_gate_result"] == "PASS"
    assert result.review_context["regime_gate_reason"] == (
        "COMPRESSION_DEFERRED_TO_CONFIRMATION_TIER"
    )
    assert result.decision == Decision.BUY


@pytest.mark.parametrize(
    ("regime", "expected_reason"),
    (
        (MarketRegime.MANIPULATION, "UNSAFE_MANIPULATION_REGIME"),
        (MarketRegime.UNKNOWN, "REGIME_DATA_UNAVAILABLE"),
    ),
)
def test_genuinely_unsafe_or_unknown_regime_still_fails_closed(
    regime, expected_reason,
):
    result = _decide_fixture(
        "USD/CAD", TrendDirection.BEARISH,
        technical=_technical(TrendDirection.BEARISH),
        price_action=_price_action(TrendDirection.BEARISH), regime=regime,
    )
    assert result.decision in {Decision.WAIT, Decision.NO_TRADE}
    assert result.review_context["regime_gate_result"] == "BLOCK"
    assert result.review_context["regime_gate_reason"] == expected_reason
    assert _candidate_blocker(result) in {"REGIME_GATE", "MANIPULATION_REGIME"}


def test_insufficient_confirmation_is_not_reported_as_regime_block():
    result = _decide_fixture(
        "EUR/USD", TrendDirection.BULLISH, technical=None,
        price_action=_price_action(None, neutral=True), execution_score=45,
        regime=MarketRegime.WEAK_TREND,
    )
    assert result.review_context["confirmation_tier"] == "INSUFFICIENT_CONFIRMATION"
    assert result.review_context["regime_gate_result"] == "PASS"
    assert _candidate_blocker(result) == "CONFIRMATION_MISSING"


@pytest.mark.parametrize(
    ("symbol", "persisted_symbol"),
    (("WTI", "USOIL"), ("BRENT", "UKOIL"), ("NATGAS", "NATGAS")),
)
def test_persisted_ig_m5_accepts_only_approved_symbol_aliases(
    symbol, persisted_symbol, monkeypatch, caplog,
):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with TemporaryDirectory() as directory:
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db")
        values = _candles(Timeframe.M5, 300, base=70.0)
        ig.candle_store.upsert(
            persisted_symbol, Timeframe.M5, values, source="IG_STREAM",
        )
        router = HybridMarketDataProvider(
            _UnavailableTD(), _HistoryYahoo(fail_m5=True), ig,
        )
        router.begin_scan(f"alias-{symbol}")
        with caplog.at_level(logging.INFO):
            selected = router.get_completed_candles(symbol, Timeframe.M5, 260)
        assert len(selected) == 260
        assert selected[-1].timestamp == values[-1].timestamp
        assert f"COMMODITY_M5_CANDIDATE | symbol={symbol}" in caplog.text
        assert "fresh=true | rejected_reason=none" in caplog.text


@pytest.mark.parametrize("symbol", ("WTI", "BRENT", "NATGAS"))
def test_energy_profiles_require_m5_and_snapshot_requests_it(symbol):
    profile = get_asset_profile(symbol)
    assert tuple(profile.preferred_timeframes) == ALL_TIMEFRAMES
    provider = _HistoryYahoo()
    snapshot = build_provider_snapshot(
        symbol, provider, timeframes=profile.preferred_timeframes,
    )
    assert Timeframe.M5 in snapshot.series
    assert any(call[1] == Timeframe.M5 for call in provider.calls)


@pytest.mark.parametrize("symbol", ("XAU/USD", "XAG/USD"))
def test_metal_profile_timeframes_remain_unchanged(symbol):
    assert tuple(get_asset_profile(symbol).preferred_timeframes) == ALL_TIMEFRAMES


@pytest.mark.parametrize(
    ("symbol", "db_symbol", "db_timeframe", "row_count", "restricted"),
    (
        ("WTI", "CC.D.CL.BMU.IP", "M5", 637, ()),
        ("BRENT", "CC.D.LCO.BMU.IP", "MINUTE_5", 600, ("XBR/USD",)),
        ("NATGAS", "EN.D.NG.FBMU3.IP", "5MINUTE", 615, ()),
    ),
)
def test_production_epic_persisted_m5_uses_real_router_and_final_readiness(
    symbol, db_symbol, db_timeframe, row_count, restricted, monkeypatch, caplog,
):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("IG_API_KEY", raising=False)
    monkeypatch.delenv("IG_IDENTIFIER", raising=False)
    monkeypatch.delenv("IG_PASSWORD", raising=False)
    with TemporaryDirectory() as directory:
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db")
        persisted = _candles(Timeframe.M5, row_count, base=70.0)
        ig.candle_store.upsert(
            symbol, Timeframe.M5, persisted, source="IG_STREAM",
        )
        with ig.candle_store._connection() as connection:
            ig.candle_store._execute(
                connection,
                "UPDATE commodity_candles SET symbol=?, timeframe=? WHERE symbol=?",
                (db_symbol, db_timeframe, symbol),
            )
            connection.commit()
        ig._historical_circuit_until = time.monotonic() + 3600
        ig._historical_circuit_reason = "ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED"
        health = ig.stream._health[symbol]
        health.price_connected = True
        health.delayed_price = True
        health.dealing_flag = "DEAL"
        health.last_price_at = datetime.now(UTC)
        health.last_mid = 100.0
        assert ig.stream.reference(symbol) is None

        yahoo = _HistoryYahoo()
        router = HybridMarketDataProvider(
            _UnavailableTD(restricted=restricted), yahoo, ig,
        )
        router.begin_scan(f"production-epic-{symbol}")
        with caplog.at_level(logging.INFO):
            direct = router.get_completed_candles(symbol, "5m", 260)
            snapshot = build_provider_snapshot(
                symbol, router,
                timeframes=get_asset_profile(symbol).preferred_timeframes,
            )
            status = next(
                item for item in router.commodity_data_status()
                if item["symbol"] == symbol
            )

        assert len(direct) == 260
        assert direct[-1].timestamp == persisted[-1].timestamp
        assert snapshot.get(Timeframe.M5).provider == "ig"
        assert status["timeframes"][Timeframe.M5]["provider"] == "ig"
        assert status["timeframes"][Timeframe.M5]["selection_reason"] == "PERSISTED_IG_M5"
        assert status["usable_for_analysis"] is True
        assert status["readiness_reason"] == "READY"
        assert not any(call[1] == Timeframe.M5 for call in yahoo.calls)
        assert (
            f"COMMODITY_M5_LOOKUP | requested_symbol={symbol} | "
            f"canonical_symbol={symbol}"
        ) in caplog.text
        assert db_symbol in caplog.text
        assert f"COMMODITY_M5_CANDIDATE | symbol={symbol}" in caplog.text
        assert "fresh=true | rejected_reason=none" in caplog.text
        assert (
            f"COMMODITY_FINAL_READINESS | symbol={symbol} | usable=true"
        ) in caplog.text


@pytest.mark.parametrize("persisted_timeframe", ("M5", "MINUTE_5", "5MINUTE"))
def test_persisted_ig_m5_accepts_known_timeframe_aliases(
    persisted_timeframe, monkeypatch,
):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with TemporaryDirectory() as directory:
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db")
        ig.candle_store.upsert(
            "WTI", Timeframe.M5, _candles(Timeframe.M5, 300), source="IG_STREAM",
        )
        with ig.candle_store._connection() as connection:
            ig.candle_store._execute(
                connection,
                "UPDATE commodity_candles SET timeframe=? WHERE symbol=?",
                (persisted_timeframe, "WTI"),
            )
            connection.commit()
        router = HybridMarketDataProvider(
            _UnavailableTD(), _HistoryYahoo(fail_m5=True), ig,
        )
        assert len(router.get_completed_candles("WTI", Timeframe.M5, 260)) == 260


def test_unknown_persisted_symbol_and_timeframe_are_not_promoted(
    monkeypatch, caplog,
):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with TemporaryDirectory() as directory:
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db")
        ig.candle_store.upsert(
            "NOT_WTI", Timeframe.M5, _candles(Timeframe.M5, 300),
            source="IG_STREAM",
        )
        with ig.candle_store._connection() as connection:
            ig.candle_store._execute(
                connection,
                "UPDATE commodity_candles SET timeframe=? WHERE symbol=?",
                ("MINUTE_1", "NOT_WTI"),
            )
            connection.commit()
        router = HybridMarketDataProvider(
            _UnavailableTD(), _HistoryYahoo(fail_m5=True), ig,
        )
        with caplog.at_level(logging.INFO), pytest.raises(MarketDataUnavailable):
            router.get_completed_candles("WTI", Timeframe.M5, 260)
        assert "COMMODITY_M5_LOOKUP | requested_symbol=WTI" in caplog.text
        assert "COMMODITY_M5_CANDIDATE | symbol=WTI" in caplog.text
        assert "rows_found=0 | valid_rows=0" in caplog.text
        assert "rejected_reason=NO_ROWS_FOUND" in caplog.text


def test_duplicate_sources_are_deduplicated_and_stream_has_priority(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with TemporaryDirectory() as directory:
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db")
        stream = _candles(Timeframe.M5, 300, base=70.0)
        rest = tuple(replace(candle, close=candle.close + 0.1) for candle in stream)
        ig.candle_store.upsert("WTI", Timeframe.M5, rest, source="IG_REST")
        ig.candle_store.upsert("WTI", Timeframe.M5, stream, source="IG_STREAM")
        router = HybridMarketDataProvider(
            _UnavailableTD(), _HistoryYahoo(fail_m5=True), ig,
        )
        selected = router.get_completed_candles("WTI", Timeframe.M5, 260)
        assert len(selected) == 260
        assert selected[-1].close == stream[-1].close


def test_incomplete_current_m5_is_dropped_but_previous_completed_is_kept(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with TemporaryDirectory() as directory:
        ig = IGMarketDataProvider(cache_path=Path(directory) / "ig.db")
        completed = list(_candles(Timeframe.M5, 260))
        current_open = datetime.fromtimestamp(
            (int(datetime.now(UTC).timestamp()) // 300) * 300, UTC,
        )
        current = replace(completed[-1], timestamp=current_open)
        ig.candle_store.upsert(
            "WTI", Timeframe.M5, (*completed, current),
            source="IG_STREAM", completed=True,
        )
        router = HybridMarketDataProvider(
            _UnavailableTD(), _HistoryYahoo(fail_m5=True), ig,
        )
        selected = router.get_completed_candles("WTI", Timeframe.M5, 260)
        assert len(selected) == 260
        assert selected[-1].timestamp == completed[-1].timestamp
        assert selected[-1].timestamp < current_open
