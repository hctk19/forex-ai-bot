from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from market_analyst.app import (
    _apply_forced_daily_signal_quota,
    _capital_protection_risk_profile,
    _empty_scan_counts,
    _finalize_pending_analyses,
)
from market_analyst.memory import AnalysisMemory
from market_analyst.models import (
    ConfidenceBreakdown,
    Decision,
    MarketAnalysis,
    MarketRegime,
    SetupQuality,
    TradeAIReview,
    TradeAIVerdict,
    TradeIdea,
    TradePlanValidation,
)
from market_analyst.trade_ai import TradeReviewResult
from market_analyst.reporting import render_telegram_analysis


NOW = datetime(2026, 9, 1, 12, tzinfo=UTC)


def _item(*, quality=SetupQuality.A_PLUS, confidence=82, symbol="EUR/USD"):
    analysis = MarketAnalysis(
        symbol, NOW, Decision.BUY, confidence, MarketRegime.STRONG_TREND,
        ConfidenceBreakdown(85, 75, 75, 75, 90, 85), "strict candidate",
        trade_idea=TradeIdea(1.1000, 1.1002, 1.0980, (1.1040,), "risk"),
        setup_quality=quality,
        trade_plan_validation=TradePlanValidation(
            True, 1.1001, "M5", .001, .0021, 2.1, .002, 1.5, (1.86,), (), (),
        ),
    )
    return {
        "profile": SimpleNamespace(symbol=symbol), "analysis": analysis,
        "news_macro": SimpleNamespace(narrative="neutral"), "now": NOW,
        "snapshot": object(),
    }


class _Memory:
    def __init__(self, performance=None):
        self.performance = performance or {
            "sample_size": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
        }
        self.reviews = []

    def daily_signal_count(self, *_args, **_kwargs):
        return 0

    def strategy_performance(self, *_args, **_kwargs):
        return self.performance

    def consecutive_realized_losses(self):
        return 0

    def record_ai_review(self, *args, **kwargs):
        self.reviews.append((args, kwargs))

    def record(self, _analysis):
        return len(self.reviews) + 1

    def record_delivery(self, *_args, **_kwargs):
        return None

    def register_pending_signal(self, *_args, **_kwargs):
        return None


class _Cooldown:
    def status(self, *_args, **_kwargs):
        return SimpleNamespace(allowed=True, last_direction=None, remaining_seconds=0)


class _Reviewer:
    def __init__(self):
        self.calls = 0
        self.assets = []

    def review_candidate(self, _analysis):
        self.calls += 1
        if _analysis is not None:
            self.assets.append(_analysis.asset)
        review = TradeAIReview(
            TradeAIVerdict.APPROVE, 90, "ok", "ok", "ok", "ok", "ok",
            "ok", "ok", (), True, True, "gpt-test", NOW, True,
        )
        return TradeReviewResult(review, False, True)


def _finalize(item, *, memory=None, ai_enabled=False, provider=None):
    counts = _empty_scan_counts()
    with patch("market_analyst.app._notify") as notify:
        _finalize_pending_analyses(
            [item], reviewer=_Reviewer(), researcher=None,
            ai_required=True, web_required=False,
            memory=memory or _Memory(), cooldown=_Cooldown(), counts=counts,
            quality_counts={"A+": 0, "A": 0, "B": 0}, provider=provider,
            ai_enabled=ai_enabled, live_execution_required=provider is not None,
        )
    return counts, notify


def test_capital_mode_disables_forced_quota_even_when_legacy_env_is_true(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    monkeypatch.setenv("FORCED_DAILY_SIGNAL_QUOTA_ENABLED", "true")
    assert _apply_forced_daily_signal_quota([], memory=_Memory(), now=NOW) == 0


def test_capital_mode_blocks_a_quality_and_low_confidence(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    for item in (
        _item(quality=SetupQuality.A, confidence=90),
        _item(quality=SetupQuality.A_PLUS, confidence=67),
    ):
        counts, notify = _finalize(item)
        assert counts["WAIT"] == 1
        assert counts["CAPITAL_PROTECTION_BLOCKED"] == 1
        notify.assert_not_called()


def test_capital_mode_fails_closed_without_ai(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    counts, notify = _finalize(_item(), ai_enabled=False)
    assert counts["AI_REVIEW_UNAVAILABLE"] == 1
    assert counts["WAIT"] == 1
    notify.assert_not_called()


def test_capital_mode_accepts_a_plus_at_realistic_68_floor(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    counts, notify = _finalize(_item(confidence=68), ai_enabled=True)
    assert counts["BUY"] == 1
    assert counts["CAPITAL_PROTECTION_BLOCKED"] == 0
    notify.assert_called_once()


def test_capital_mode_blocks_manual_m5_reference_even_after_ai_approval(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    provider = SimpleNamespace(final_execution_quality=lambda _snapshot: object())
    live = SimpleNamespace(
        passed=True, fill_price=1.1001, actual_rr=1.86,
        quote_age_seconds=30.0, spread_to_stop=None, blockers=(),
        details={"manual_price_verification_required": True, "execution_mode": "FX_CLOSED_M5_MANUAL_VERIFY"},
    )
    with patch("market_analyst.app.assess_live_execution", return_value=live):
        counts, notify = _finalize(_item(), ai_enabled=True, provider=provider)
    assert counts["LIVE_EXECUTION_BLOCKED"] == 1
    assert counts["WAIT"] == 1
    notify.assert_not_called()


def test_capital_mode_allows_audited_delayed_m5_path_for_all_five_commodities(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    monkeypatch.setenv("CAPITAL_PROTECTION_ALLOW_DELAYED_COMMODITY_M5", "true")
    provider = SimpleNamespace(final_execution_quality=lambda _snapshot: object())
    live = SimpleNamespace(
        passed=True, fill_price=100.0, actual_rr=1.9,
        quote_age_seconds=120.0, spread_to_stop=None, blockers=(),
        details={
            "manual_price_verification_required": True,
            "execution_mode": "IG_CLOSED_M5_MANUAL_VERIFY",
            "live_price_verified": False,
            "spread_verified": False,
            "quote_age_seconds": 120.0,
        },
    )
    for symbol in ("XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS"):
        with patch("market_analyst.app.assess_live_execution", return_value=live):
            counts, notify = _finalize(
                _item(symbol=symbol), ai_enabled=True, provider=provider,
            )
        assert counts["BUY"] == 1, symbol
        assert counts["LIVE_EXECUTION_BLOCKED"] == 0, symbol
        notify.assert_called_once()


def test_capital_mode_allows_strict_audited_delayed_index_path(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    monkeypatch.setenv("CAPITAL_PROTECTION_ALLOW_DELAYED_INDEX_M5", "true")
    provider = SimpleNamespace(final_execution_quality=lambda _snapshot: object())
    live = SimpleNamespace(
        passed=True, fill_price=100.0, actual_rr=1.9,
        quote_age_seconds=120.0, spread_to_stop=None, blockers=(),
        details={
            "manual_price_verification_required": True,
            "execution_mode": "IG_CLOSED_M5_MANUAL_VERIFY",
            "live_price_verified": False,
            "spread_verified": False,
            "quote_age_seconds": 120.0,
        },
    )
    for symbol in ("NAS100", "SPX500", "US30", "GER40", "UK100"):
        with patch("market_analyst.app.assess_live_execution", return_value=live):
            counts, notify = _finalize(
                _item(symbol=symbol), ai_enabled=True, provider=provider,
            )
        assert counts["BUY"] == 1, symbol
        assert counts["LIVE_EXECUTION_BLOCKED"] == 0, symbol
        notify.assert_called_once()


def test_opportunity_review_order_prioritizes_metals_energy_and_indices(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    monkeypatch.setenv("CAPITAL_PROTECTION_OPPORTUNITY_PRIORITY_ENABLED", "true")
    reviewer = _Reviewer()
    counts = _empty_scan_counts()
    items = [
        _item(symbol="EUR/USD"), _item(symbol="NAS100"),
        _item(symbol="BRENT"), _item(symbol="XAU/USD"),
    ]
    with patch("market_analyst.app._notify", return_value=True):
        _finalize_pending_analyses(
            items, reviewer=reviewer, researcher=None,
            ai_required=True, web_required=False,
            memory=_Memory(), cooldown=_Cooldown(), counts=counts,
            quality_counts={"A+": 0, "A": 0, "B": 0}, provider=None,
            ai_enabled=True, live_execution_required=False,
        )
    assert reviewer.assets == ["XAU/USD", "BRENT", "NAS100", "EUR/USD"]


def test_capital_mode_stops_strategy_below_rolling_winrate(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    memory = _Memory({
        "sample_size": 8, "wins": 2, "losses": 6, "win_rate": 25.0,
    })
    counts, notify = _finalize(_item(), memory=memory, ai_enabled=True)
    assert counts["CAPITAL_PROTECTION_BLOCKED"] == 1
    assert counts["WAIT"] == 1
    notify.assert_not_called()


def test_strategy_performance_isolated_by_version(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    for index in range(9):
        version = "strict-v1-20260901" if index < 8 else "old-strategy"
        analysis = replace(
            _item()["analysis"],
            review_context={"strategy_version": version},
        )
        analysis_id = memory.record(analysis)
        outcome = "WIN" if index < 2 else "LOSS"
        memory.record_signal_snapshot(
            analysis_id, "4h", price=1.0,
            max_favorable_excursion=0.0, max_adverse_excursion=0.0,
            tp1_hit=outcome == "WIN", tp2_hit=False,
            sl_hit=outcome == "LOSS", outcome=outcome,
        )
    result = memory.strategy_performance("strict-v1-20260901", limit=8)
    assert result == {
        "sample_size": 8, "wins": 2, "losses": 6, "win_rate": 25.0,
    }


def test_dynamic_risk_is_explicit_in_telegram_without_fixed_dollars():
    analysis = replace(
        _item()["analysis"],
        review_context={
            "capital_protection_mode": True,
            "paper_only": False,
            "strategy_version": "strict-v1-20260901",
            "recommended_risk_percent": 0.75,
            "risk_tier": "STANDART",
        },
    )
    message = render_telegram_analysis(analysis)
    assert "Risk kademesi: STANDART" in message
    assert "Önerilen özsermaye riski: %0.75" in message
    assert "Lotu sabit seçme" in message
    assert "$2.50" not in message


def test_capital_mode_reviews_every_qualifying_candidate_without_daily_cap(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_MODE", "true")
    monkeypatch.setenv("CAPITAL_PROTECTION_MAX_SIGNALS_PER_DAY", "1")
    reviewer = _Reviewer()
    memory = _Memory()
    counts = _empty_scan_counts()
    items = [_item(), _item()]
    with patch("market_analyst.app._notify", return_value=True) as notify:
        pipeline = _finalize_pending_analyses(
            items, reviewer=reviewer, researcher=None,
            ai_required=True, web_required=False,
            memory=memory, cooldown=_Cooldown(), counts=counts,
            quality_counts={"A+": 0, "A": 0, "B": 0}, provider=None,
            ai_enabled=True, live_execution_required=False,
        )
    assert pipeline["ai_selected"] == 2
    assert reviewer.calls == 2
    assert notify.call_count == 2
    assert counts["BUY"] == 2
    assert counts["CAPITAL_PROTECTION_BLOCKED"] == 0


def test_risk_profile_uses_quality_ai_confirmation_and_regime(monkeypatch):
    monkeypatch.setenv("CAPITAL_PROTECTION_BASE_RISK_PERCENT", "0.40")
    monkeypatch.setenv("CAPITAL_PROTECTION_STANDARD_RISK_PERCENT", "0.70")
    monkeypatch.setenv("CAPITAL_PROTECTION_TOP_RISK_PERCENT", "0.90")
    review = _Reviewer().review_candidate(None).review
    top = replace(
        _item(confidence=88)["analysis"], ai_review=review,
        review_context={"confirmation_tier": "STRONG_CONFIRMATION"},
    )
    base = replace(
        _item(confidence=76)["analysis"], ai_review=review,
        regime=MarketRegime.WEAK_TREND,
    )
    assert _capital_protection_risk_profile(top) == (0.9, "SEÇKİN")
    assert _capital_protection_risk_profile(base) == (0.4, "TEMKİNLİ")
