from dataclasses import replace
from datetime import UTC, datetime

from market_analyst.models import TradeAIReview, TradeAIVerdict
from market_analyst.trade_ai import build_trade_review_prompt, calibrate_trade_review, trade_review_snapshot
from tests.test_trade_plan_and_final_ai_review import _candidate
from market_analyst.models import Decision


def _strong_candidate():
    candidate = _candidate(Decision.BUY)
    context = dict(candidate.review_context)
    context.update({
        "confirmation_tier": "STRONG_CONFIRMATION",
        "trend_path": "STRICT",
        "trend_dominant_weight": 95,
        "trend_opposing_weight": 0,
        "price_action_contradiction": False,
        "regime_gate_actual": "strong_trend",
    })
    return replace(candidate, review_context=context)


def _review(*, verdict=TradeAIVerdict.REJECT, timing="ENTER_NOW", balance="SUPPORTS",
            confidence=84, levels=True, risk=True, data=True, event=True,
            correlation=True, session=True):
    return TradeAIReview(
        verdict=verdict,
        confidence=confidence,
        summary="Deterministik setup işlem için yeterli; yalnız olağan piyasa kusurları var.",
        decision_reason="M5 nötrlüğü tek başına veto değil.",
        technical_assessment="Teknik kanıt yönü destekliyor.",
        structure_assessment="Yapı yönle uyumlu.",
        level_assessment="Entry, SL ve TP makul.",
        news_macro_assessment="Doğrudan materyal karşıt haber yok.",
        risk_assessment="Risk kabul edilebilir.",
        warnings=("M5 nötr",),
        levels_plausible=levels,
        risk_acceptable=risk,
        model="test",
        reviewed_at=datetime.now(UTC),
        available=True,
        timing=timing,
        evidence_balance=balance,
        data_quality_acceptable=data,
        event_risk_acceptable=event,
        correlation_consistent=correlation,
        session_execution_acceptable=session,
    )


def test_prompt_says_perfection_is_not_required_and_defines_three_way_contract():
    prompt = build_trade_review_prompt(trade_review_snapshot(_strong_candidate()))
    assert "Görevin kusursuz setup aramak değildir" in prompt
    assert "APPROVE + timing=ENTER_NOW = APPROVE_NOW" in prompt
    assert "NO_OPINION + timing=WAIT_RETEST" in prompt
    assert "REJECT + timing=AVOID = gerçek veto" in prompt
    assert "M5'in nötr olması" in prompt
    assert "RR'nin 1.20-1.30" in prompt


def test_internally_inconsistent_a_plus_reject_can_be_reconciled_to_approve():
    calibrated = calibrate_trade_review(_strong_candidate(), _review())
    assert calibrated.verdict == TradeAIVerdict.APPROVE
    assert calibrated.timing == "ENTER_NOW"
    assert calibrated.decision_reason.startswith(("STRUCTURED_APPROVAL_RECONCILIATION", "MACRO_EXECUTION_ONLY_RECONCILIATION"))


def test_wait_retest_without_material_veto_is_temporary_not_permanent_reject():
    calibrated = calibrate_trade_review(
        _strong_candidate(), _review(timing="WAIT_RETEST", balance="MIXED", confidence=78),
    )
    assert calibrated.verdict == TradeAIVerdict.NO_OPINION
    assert calibrated.timing == "WAIT_RETEST"
    assert calibrated.decision_reason.startswith("WAIT_RETEST_NO_MATERIAL_VETO")


def test_real_event_veto_is_never_upgraded():
    calibrated = calibrate_trade_review(
        _strong_candidate(), _review(event=False, timing="WAIT_RETEST"),
    )
    assert calibrated.verdict == TradeAIVerdict.REJECT
    assert calibrated.timing == "AVOID"


def test_contradictory_evidence_is_never_upgraded():
    calibrated = calibrate_trade_review(
        _strong_candidate(), _review(balance="CONTRADICTS", timing="ENTER_NOW"),
    )
    assert calibrated.verdict == TradeAIVerdict.REJECT
    assert calibrated.timing == "AVOID"
