"""Deterministic final safety checks for actionable manual-trade plans.

The checks in this module do not create a direction or move a level.  They can
only keep an already valid plan actionable or downgrade it to ``SETUP_WATCH``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from math import isfinite
import os
from typing import Mapping, Sequence

from .assets import AssetClass, get_asset_profile
from .decision import ExecutionQuality
from .execution_distance import minimum_stop_atr, stop_atr_below_floor
from .models import Decision, MarketAnalysis, MarketRegime, SetupQuality


_DELAYED_M5_FALLBACK_ASSETS = frozenset({
    "XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS",
})
_DELAYED_INDEX_M5_FALLBACK_ASSETS = frozenset({
    "GER40", "UK100", "US30", "NAS100", "SPX500",
})


@dataclass(frozen=True)
class SignalSafetyAssessment:
    passed: bool
    blockers: Sequence[str]
    warnings: Sequence[str]
    metrics: Mapping[str, object]
    hard_blockers: Sequence[str] = ()
    soft_flags: Sequence[str] = ()

    @property
    def primary_code(self) -> str:
        source = self.hard_blockers or self.blockers
        return str(source[0]).split(":", 1)[0] if source else "PASS"

    @property
    def requires_ai_review(self) -> bool:
        return self.passed and bool(self.soft_flags)


@dataclass(frozen=True)
class LiveExecutionAssessment:
    passed: bool
    blockers: Sequence[str]
    fill_price: float | None
    actual_rr: float | None
    quote_age_seconds: float | None
    spread_to_stop: float | None
    details: Mapping[str, object]

    @property
    def primary_code(self) -> str:
        return str(self.blockers[0]).split(":", 1)[0] if self.blockers else "PASS"


def assess_signal_safety(analysis: MarketAnalysis) -> SignalSafetyAssessment:
    """Apply fail-closed quality rules to an existing A/A+ BUY/SELL plan."""
    if analysis.decision not in {Decision.BUY, Decision.SELL} or analysis.trade_idea is None:
        return SignalSafetyAssessment(True, (), (), {"applicable": False})

    context = dict(analysis.review_context) if isinstance(analysis.review_context, Mapping) else {}
    technical = context.get("technical_evidence")
    technical = technical if isinstance(technical, Mapping) else {}
    indicators = technical.get("indicators")
    indicators = indicators if isinstance(indicators, Sequence) and not isinstance(indicators, (str, bytes)) else ()
    direction = analysis.decision.value
    profile = get_asset_profile(analysis.asset)
    hard_blockers: list[str] = []
    soft_flags: list[str] = []
    warnings: list[str] = []

    decision_soft_penalties = context.get("decision_soft_penalties", ())
    if isinstance(decision_soft_penalties, Sequence) and not isinstance(
        decision_soft_penalties, (str, bytes),
    ):
        if "PRICE_ACTION_REJECTION_AI_REVIEW" in decision_soft_penalties:
            soft_flags.append(
                "PRICE_ACTION_REJECTION_CONFLICT: güçlü trendle çelişen tek mumluk "
                "reddedilme fitili zorunlu AI incelemesi gerektiriyor."
            )
        if "PRICE_ACTION_FALSE_BREAKOUT_AI_REVIEW" in decision_soft_penalties:
            soft_flags.append(
                "PRICE_ACTION_FALSE_BREAKOUT_CONFLICT: güçlü trendle çelişen tek "
                "başarısız kırılım zorunlu AI incelemesi gerektiriyor."
            )
        if "TARGET_MICRO_ZONE_BYPASS_AI_REVIEW" in decision_soft_penalties:
            soft_flags.append(
                "TARGET_MICRO_ZONE_BYPASS: zayıf M5 mikro hedefi güçlü yapı "
                "kanıtıyla aşıldı; plan zorunlu AI incelemesi gerektiriyor."
            )

    minimum_confidence = _env_float("STRICT_MIN_CONFIDENCE", 64.0)
    if analysis.setup_quality == SetupQuality.A_PLUS:
        absolute_minimum_confidence = _env_float("A_PLUS_ABSOLUTE_MIN_CONFIDENCE", 52.0)
    elif analysis.setup_quality == SetupQuality.A:
        absolute_minimum_confidence = _env_float("A_ABSOLUTE_MIN_CONFIDENCE", 50.0)
    else:
        absolute_minimum_confidence = _env_float("B_ABSOLUTE_MIN_CONFIDENCE", 60.0)
    if analysis.confidence < absolute_minimum_confidence:
        hard_blockers.append(
            f"CONFIDENCE_HARD_FLOOR: güven %{analysis.confidence}; mutlak minimum "
            f"%{absolute_minimum_confidence:.0f}."
        )
    elif analysis.confidence < minimum_confidence:
        soft_flags.append(
            f"LOW_CONFIDENCE: güven %{analysis.confidence}; sıkı mod minimumu %{minimum_confidence:.0f}."
        )

    execution_context = context.get("execution")
    if isinstance(execution_context, Mapping):
        spread_state = str(execution_context.get("spread_state") or "").casefold()
        spread_known = execution_context.get("spread_is_acceptable") is not None
        if spread_state == "unknown" or not spread_known:
            warnings.append(
                "UNKNOWN_SPREAD_FINAL_LIVE_CHECK_REQUIRED: ön incelemede spread bilinmiyor; "
                "bu tek başına blok değildir, final broker yürütme kapısında doğrulanmalıdır."
            )

    dominant = _number(context.get("trend_dominant_weight"))
    opposing = _number(context.get("trend_opposing_weight"))
    alignment = _number(context.get("trend_alignment_score"))
    margin = dominant - opposing if dominant is not None and opposing is not None else None
    minimum_margin = _env_float("STRICT_MIN_TREND_WEIGHT_MARGIN", 20.0)
    maximum_opposing = _env_float("STRICT_MAX_OPPOSING_TREND_WEIGHT", 20.0)
    if margin is None:
        hard_blockers.append("TREND_EVIDENCE_UNAVAILABLE: yön ağırlıkları son kontrolde mevcut değil.")
    elif margin < minimum_margin or opposing > maximum_opposing:
        soft_flags.append(
            f"MTF_CONFLICT: baskın/karşıt ağırlık {dominant:.0f}/{opposing:.0f}; "
            f"minimum fark {minimum_margin:.0f}, maksimum karşıt {maximum_opposing:.0f}."
        )

    if analysis.regime in {
        MarketRegime.WEAK_TREND, MarketRegime.RANGE, MarketRegime.MEAN_REVERSION,
        MarketRegime.COMPRESSION, MarketRegime.ACCUMULATION, MarketRegime.DISTRIBUTION,
    }:
        soft_flags.append(f"REGIME_NOT_STRICT: {analysis.regime.value} rejimi yeni giriş için AI teyidi gerektiriyor.")

    bollinger = _indicator(indicators, "Bollinger20x2")
    rsi = _indicator(indicators, "RSI14")
    bb_position = _number(bollinger.get("value")) if bollinger else None
    rsi_value = _number(rsi.get("value")) if rsi else None
    bb_limit = _env_float("STRICT_BOLLINGER_CHASE_LIMIT", 0.95)
    if direction == "BUY" and bb_position is not None and bb_position >= bb_limit:
        soft_flags.append(f"CHASE_BOLLINGER: alış fiyatı Bollinger aralığının %{bb_position * 100:.0f} seviyesinde.")
    if direction == "SELL" and bb_position is not None and bb_position <= 1.0 - bb_limit:
        soft_flags.append(f"CHASE_BOLLINGER: satış fiyatı Bollinger aralığının %{bb_position * 100:.0f} seviyesinde.")
    if direction == "BUY" and rsi_value is not None and rsi_value >= _env_float("STRICT_RSI_HIGH", 70.0):
        soft_flags.append(f"CHASE_RSI: alış momentumu RSI {rsi_value:.1f} ile aşırı uzamış.")
    if direction == "SELL" and rsi_value is not None and rsi_value <= _env_float("STRICT_RSI_LOW", 30.0):
        soft_flags.append(f"CHASE_RSI: satış momentumu RSI {rsi_value:.1f} ile aşırı uzamış.")

    validation = analysis.trade_plan_validation
    stop_atr = _number(getattr(validation, "stop_atr_multiple", None))
    tp1_atr = (
        _number(analysis.trade_idea.target_details[0].atr_multiple)
        if analysis.trade_idea and analysis.trade_idea.target_details
        else (
            abs(analysis.trade_idea.targets[0] - validation.reference_price)
            / validation.setup_atr
            if analysis.trade_idea and analysis.trade_idea.targets
            and validation is not None and validation.setup_atr > 0
            else None
        )
    )
    actual_rr = (
        _number(validation.tp_rr_values[0])
        if validation is not None and validation.tp_rr_values else None
    )
    selected_source = str(context.get("target_micro_zone_selected_source") or "")
    controlled_index_micro_path = (
        profile.asset_class == AssetClass.INDEX
        and bool(context.get("target_micro_zone_bypass_used"))
        and analysis.setup_quality in {SetupQuality.A, SetupQuality.A_PLUS}
        and analysis.regime in {
            MarketRegime.STRONG_TREND, MarketRegime.BREAKOUT,
            MarketRegime.EXPANSION,
        }
        and alignment is not None and alignment >= 90
        and dominant is not None and dominant >= 85
        and opposing is not None and opposing <= 5
        and actual_rr is not None and actual_rr >= profile.minimum_rr
        and tp1_atr is not None and tp1_atr >= 0.90
        and selected_source.startswith(("M15 ", "H1 ", "H4 ", "Daily ", "Weekly "))
    )
    minimum_stop_atr = (
        _env_float("STRICT_CONTROLLED_INDEX_MIN_STOP_ATR", 0.50)
        if controlled_index_micro_path else _minimum_stop_atr(profile.asset_class)
    )
    if controlled_index_micro_path:
        soft_flags.append(
            "CONTROLLED_INDEX_MICRO_PLAN: sıkı MTF ve gerçek HTF hedefli endeks "
            "planı zorunlu AI ve canlı IG yürütme incelemesi gerektiriyor."
        )
    if stop_atr is None:
        hard_blockers.append("STOP_EVIDENCE_UNAVAILABLE: stop/ATR oranı mevcut değil.")
    elif stop_atr_below_floor(stop_atr, minimum_stop_atr):
        hard_blockers.append(
            f"STOP_TOO_TIGHT: stop {stop_atr:.2f} ATR; {profile.asset_class.value} sıkı mod minimumu {minimum_stop_atr:.2f} ATR."
        )

    opposing_zone = _opposing_zone_details(analysis)
    if opposing_zone is not None:
        if _confirmed_setup_watch_matches(analysis, opposing_zone):
            soft_flags.append(
                "CONFIRMED_WATCH_BREAKOUT: daha önce izlemeye alınan karşıt bölge "
                "iki kapanış veya kırılım-retest ile doğrulandı; zamanlama zorunlu AI "
                "incelemesine bırakıldı."
            )
        elif _opposing_zone_edge_ai_eligible(analysis, opposing_zone):
            soft_flags.append(
                "OPPOSING_ZONE_EDGE_AI_REVIEW: giriş karşıt bölgenin yalnız kenarında; "
                "güçlü A/A+ teyitli plan zorunlu AI zamanlama incelemesine gönderildi."
            )
        else:
            hard_blockers.append(
                "OPPOSING_ZONE_ENTRY: giriş "
                f"{opposing_zone['timeframe']} {opposing_zone['kind']} bölgesinin içinde; "
                "kırılım teyidi olmadan işlem açılamaz."
            )

    macd = _indicator(indicators, "MACD")
    macd_direction = _enum_value(macd.get("direction")) if macd else ""
    expected_macd = "bullish" if direction == "BUY" else "bearish"
    if macd_direction and macd_direction not in {expected_macd, "neutral"}:
        if analysis.regime in {MarketRegime.BREAKOUT, MarketRegime.WEAK_TREND} or (margin is not None and margin < 45):
            soft_flags.append(f"MOMENTUM_CONFLICT: MACD yönü {macd_direction}, plan yönü {direction}.")
        else:
            warnings.append(f"MOMENTUM_WARNING: MACD yönü {macd_direction}, plan yönü {direction}.")

    adx_slope = _number(technical.get("adx_slope"))
    if analysis.regime == MarketRegime.BREAKOUT and adx_slope is not None and adx_slope < -0.5:
        soft_flags.append(f"BREAKOUT_FADING: kırılım rejiminde ADX eğimi {adx_slope:+.2f}/mum.")

    # Controlled near-miss AI bridge: do not auto-approve borderline setups.
    # When every deterministic trade-plan gate has already passed, narrowly
    # reclassify only the two timing/context blockers below as mandatory AI
    # review.  This keeps hard stop/target/data/manipulation failures closed.
    hard_codes = {item.split(":", 1)[0] for item in hard_blockers}
    bridge_enabled = _env_bool("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", True)
    bridge_allowed_codes = {"CONFIDENCE_HARD_FLOOR", "OPPOSING_ZONE_ENTRY"}
    bridge_validation_ok = bool(
        validation is not None
        and validation.is_valid
        and validation.tp_rr_values
        and float(validation.tp_rr_values[0]) + 1e-9 >= float(validation.minimum_rr)
    )
    bridge_confirmation_ok = str(context.get("confirmation_tier", "")) in {
        "NORMAL_CONFIRMATION", "STRONG_CONFIRMATION",
    }
    timeframe_trends = context.get("timeframe_trends")
    timeframe_trends = timeframe_trends if isinstance(timeframe_trends, Mapping) else {}
    expected_trend = "bullish" if direction == "BUY" else "bearish"
    h1_trend = _trend_direction_value(timeframe_trends.get("1h"))
    m15_trend = _trend_direction_value(timeframe_trends.get("15m"))
    m5_trend = _trend_direction_value(timeframe_trends.get("5m"))
    h4_trend = _trend_direction_value(timeframe_trends.get("4h"))
    strict_intraday_bridge = (
        h1_trend == expected_trend
        and m15_trend == expected_trend
        and h4_trend in {expected_trend, "neutral", ""}
    )
    # Scalp-neutral bridge: in a strongly confirmed A+ continuation setup,
    # neutral M5/M15 candles are timing information, not an automatic veto.
    # We still require H1 direction, non-opposing H4, valid RR/plan and no
    # manipulation regime; the candidate must then pass mandatory web+AI.
    scalp_neutral_bridge = (
        analysis.setup_quality == SetupQuality.A_PLUS
        and str(context.get("confirmation_tier", "")) == "STRONG_CONFIRMATION"
        and h1_trend == expected_trend
        and h4_trend in {expected_trend, "neutral", ""}
        and m15_trend in {expected_trend, "neutral", ""}
        and m5_trend in {expected_trend, "neutral", ""}
        and _number(context.get("trend_opposing_weight")) in {None, 0.0}
    )
    # High-dominance normal-confirmation bridge: a valid A/A+ scalp plan that
    # has passed stop/target/RR/quality gates must not be removed from the AI
    # pipeline solely because its current M5 reference sits inside an H1
    # opposing zone.  This is *not* an auto-entry permission: it only turns the
    # timing problem into mandatory web + Trade-AI review.  Require exceptional
    # intraday agreement and zero opposing trend weight so mixed setups remain
    # fail-closed.
    dominant_value = _number(context.get("trend_dominant_weight"))
    opposing_value = _number(context.get("trend_opposing_weight"))
    normal_h1_zone_ai_bridge = (
        analysis.setup_quality in {SetupQuality.A, SetupQuality.A_PLUS}
        and str(context.get("confirmation_tier", "")) in {
            "NORMAL_CONFIRMATION", "STRONG_CONFIRMATION",
        }
        and h1_trend == expected_trend
        and h4_trend in {expected_trend, "neutral", ""}
        and m15_trend == expected_trend
        and m5_trend in {expected_trend, "neutral", ""}
        and (dominant_value is not None and dominant_value >= _env_float(
            "AI_OPPOSING_ZONE_BRIDGE_MIN_DOMINANT_WEIGHT", 85.0
        ))
        and opposing_value in {None, 0.0}
    )
    bridge_intraday_trend_ok = (
        strict_intraday_bridge or scalp_neutral_bridge or normal_h1_zone_ai_bridge
    )
    bridge_confidence_ok = analysis.confidence >= (
        absolute_minimum_confidence - _env_float("AI_NEAR_MISS_CONFIDENCE_GRACE", 1.0)
    )
    bridge_zone_ok = True
    if "OPPOSING_ZONE_ENTRY" in hard_codes:
        zone_tf = str((opposing_zone or {}).get("timeframe") or "").casefold()
        bridge_zone_ok = zone_tf in {"5m", "15m", "1h"}
        if normal_h1_zone_ai_bridge:
            bridge_zone_ok = zone_tf == "1h"
    near_miss_bridge = bool(
        bridge_enabled
        and hard_codes
        and hard_codes.issubset(bridge_allowed_codes)
        and analysis.setup_quality in {SetupQuality.A, SetupQuality.A_PLUS}
        and bridge_validation_ok
        and bridge_confirmation_ok
        and bridge_intraday_trend_ok
        and bridge_confidence_ok
        and bridge_zone_ok
        and analysis.regime not in {MarketRegime.MANIPULATION, MarketRegime.UNKNOWN}
    )
    if near_miss_bridge:
        bridged = tuple(hard_blockers)
        hard_blockers.clear()
        soft_flags.extend(
            f"NEAR_MISS_AI_BRIDGE_{item.split(':', 1)[0]}: {item.split(':', 1)[1].strip()}"
            for item in bridged
        )
        soft_flags.append(
            "NEAR_MISS_AI_BRIDGE: A/A+ plan tüm matematiksel işlem kapılarını geçti; "
            "sınırdaki güven/zamanlama riski zorunlu web + Trade AI incelemesine bırakıldı."
        )

    metrics = {
        "applicable": True,
        "direction": direction,
        "confidence": analysis.confidence,
        "dominant_weight": dominant,
        "opposing_weight": opposing,
        "trend_margin": margin,
        "alignment_score": alignment,
        "bollinger_position": bb_position,
        "rsi": rsi_value,
        "stop_atr": stop_atr,
        "minimum_stop_atr": minimum_stop_atr,
        "tp1_atr": tp1_atr,
        "actual_rr": actual_rr,
        "controlled_index_micro_path": controlled_index_micro_path,
        "regime": analysis.regime.value,
        "absolute_minimum_confidence": absolute_minimum_confidence,
        "opposing_zone": opposing_zone,
        "hard_blocker_codes": tuple(item.split(":", 1)[0] for item in hard_blockers),
        "soft_flag_codes": tuple(item.split(":", 1)[0] for item in soft_flags),
        "near_miss_ai_bridge": near_miss_bridge,
    }
    all_issues = tuple((*hard_blockers, *soft_flags))
    return SignalSafetyAssessment(
        not hard_blockers, all_issues, tuple(warnings), metrics,
        tuple(hard_blockers), tuple(soft_flags),
    )


def assess_live_execution(
    analysis: MarketAnalysis,
    execution: ExecutionQuality,
    *,
    now: datetime | None = None,
) -> LiveExecutionAssessment:
    """Validate an IG reference against the unchanged plan before alerting.

    Live bid/ask remains the primary path.  Explicitly tagged completed-M5
    references are manual-only and are never treated as spread-verified or
    automatically executable quotes.
    """
    now = (now or datetime.now(UTC)).astimezone(UTC)
    idea = analysis.trade_idea
    if analysis.decision not in {Decision.BUY, Decision.SELL} or idea is None:
        return LiveExecutionAssessment(False, ("NOT_ACTIONABLE: işlem planı mevcut değil.",), None, None, None, None, {})

    blockers: list[str] = []
    provider = str(execution.provider or "")
    source = str(execution.reference_price_source or "")
    manual_m5 = execution.proxy_type == "closed_m5_manual_verification"
    fx_manual_m5 = execution.proxy_type == "fx_closed_m5_manual_verification"
    delayed_stream_manual = execution.proxy_type == "ig_delayed_stream_manual_verification"
    manual_reference = manual_m5 or fx_manual_m5 or delayed_stream_manual
    if (
        not fx_manual_m5
        and "ig" not in provider.casefold()
        and "ig" not in source.casefold()
    ):
        blockers.append("IG_QUOTE_REQUIRED: son fiyat IG kaynağından gelmedi.")
    if delayed_stream_manual:
        if analysis.asset not in _DELAYED_INDEX_M5_FALLBACK_ASSETS:
            blockers.append("IG_DELAYED_STREAM_SCOPE: yalnız denetlenmiş endekslerde kullanılabilir.")
        if execution.delayed_price is not True:
            blockers.append("IG_DELAYED_STREAM_INVALID: fallback yalnız gecikmeli IG stream için geçerlidir.")
        if not _env_bool("IG_DELAYED_INDEX_STREAM_FALLBACK_ENABLED", True):
            blockers.append("IG_DELAYED_STREAM_DISABLED: gecikmeli IG stream fallback kapalı.")
        context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
        review = analysis.ai_review
        review_verdict = (
            str(getattr(getattr(review, "verdict", None), "value", ""))
            if review is not None else ""
        )
        if review is None or not getattr(review, "available", False) or review_verdict != "APPROVE":
            blockers.append("IG_DELAYED_STREAM_AI: zorunlu AI onayı bulunmuyor.")
        min_ai_conf = int(_env_float("IG_DELAYED_INDEX_STREAM_MIN_AI_CONFIDENCE", 75.0))
        ai_conf = int(getattr(review, "confidence", 0) or 0) if review is not None else 0
        if ai_conf < min_ai_conf:
            blockers.append(
                f"IG_DELAYED_STREAM_AI_CONFIDENCE: AI güven %{ai_conf}; minimum %{min_ai_conf}."
            )
        min_signal_conf = int(_env_float("IG_DELAYED_INDEX_STREAM_MIN_SIGNAL_CONFIDENCE", 52.0))
        if analysis.confidence < min_signal_conf:
            blockers.append(
                f"IG_DELAYED_STREAM_SIGNAL_CONFIDENCE: setup güven %{analysis.confidence}; minimum %{min_signal_conf}."
            )
        if analysis.setup_quality not in {SetupQuality.A, SetupQuality.A_PLUS}:
            blockers.append("IG_DELAYED_STREAM_QUALITY: yalnız A/A+ endeks planı kullanılabilir.")
        if context.get("trend_path") != "STRICT":
            blockers.append("IG_DELAYED_STREAM_TREND: yalnız sıkı MTF trend yolu kullanılabilir.")
        if context.get("confirmation_tier") != "STRONG_CONFIRMATION":
            blockers.append("IG_DELAYED_STREAM_CONFIRMATION: güçlü teyit zorunludur.")
    elif fx_manual_m5:
        if get_asset_profile(analysis.asset).asset_class != AssetClass.FOREX:
            blockers.append(
                "FX_M5_FALLBACK_SCOPE: manuel FX M5 fallback yalnız döviz çiftlerinde kullanılabilir."
            )
        if not _env_bool("FX_MANUAL_M5_FALLBACK_ENABLED", True):
            blockers.append("FX_M5_FALLBACK_DISABLED: manuel FX M5 fallback kapalı.")
    elif manual_m5:
        manual_index = analysis.asset in _DELAYED_INDEX_M5_FALLBACK_ASSETS
        if analysis.asset not in _DELAYED_M5_FALLBACK_ASSETS | _DELAYED_INDEX_M5_FALLBACK_ASSETS:
            blockers.append("IG_M5_FALLBACK_SCOPE: M5 fallback yalnız denetlenmiş emtia ve endekslerde kullanılabilir.")
        if execution.delayed_price is not True:
            blockers.append("IG_M5_FALLBACK_INVALID: M5 fallback yalnız gecikmeli IG fiyatında kullanılabilir.")
        enabled_name = (
            "IG_DELAYED_INDEX_M5_FALLBACK_ENABLED"
            if manual_index else "IG_DELAYED_COMMODITY_M5_FALLBACK_ENABLED"
        )
        if not _env_bool(enabled_name, True):
            blockers.append("IG_M5_FALLBACK_DISABLED: gecikmeli fiyat için M5 fallback kapalı.")
        if manual_index:
            context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
            review = analysis.ai_review
            review_verdict = (
                str(getattr(getattr(review, "verdict", None), "value", ""))
                if review is not None else ""
            )
            if review is None or not getattr(review, "available", False) or review_verdict != "APPROVE":
                blockers.append("IG_DELAYED_INDEX_AI: zorunlu AI onayı bulunmuyor.")
            minimum_confidence = int(_env_float("IG_DELAYED_INDEX_MIN_CONFIDENCE", 70.0))
            if analysis.confidence < minimum_confidence:
                blockers.append(
                    f"IG_DELAYED_INDEX_CONFIDENCE: güven %{analysis.confidence}; minimum %{minimum_confidence}."
                )
            if analysis.setup_quality not in {SetupQuality.A, SetupQuality.A_PLUS}:
                blockers.append("IG_DELAYED_INDEX_QUALITY: yalnız A/A+ endeks planı kullanılabilir.")
            if context.get("trend_path") != "STRICT":
                blockers.append("IG_DELAYED_INDEX_TREND: yalnız sıkı MTF trend yolu kullanılabilir.")
            if context.get("confirmation_tier") != "STRONG_CONFIRMATION":
                blockers.append("IG_DELAYED_INDEX_CONFIRMATION: güçlü teyit zorunludur.")
    elif not fx_manual_m5:
        if execution.delayed_price is None:
            blockers.append("IG_DELAY_STATUS_UNKNOWN: IG fiyatının gecikmesiz olduğu doğrulanamadı.")
        elif execution.delayed_price is True:
            blockers.append("IG_DELAYED_PRICE: IG fiyatı gecikmeli olarak işaretlenmiş.")
    if execution.market_open is not True:
        blockers.append("IG_MARKET_NOT_EXECUTABLE: IG yeni giriş durumunu açık olarak doğrulamadı.")
    if not execution.data_is_fresh:
        blockers.append("IG_QUOTE_STALE: IG yürütme verisi güncel değil.")
    if not manual_reference and execution.spread_is_acceptable is not True:
        blockers.append("IG_SPREAD_UNACCEPTABLE: güncel IG spreadi sınırı geçiyor veya doğrulanamadı.")

    bid = _number(execution.bid)
    ask = _number(execution.ask)
    if manual_reference:
        fill = _number(execution.reference_price)
        if fill is None or fill <= 0:
            blockers.append("M5_REFERENCE_UNAVAILABLE: geçerli tamamlanmış M5 kapanışı yok.")
    else:
        if bid is None or ask is None or bid <= 0 or ask < bid:
            blockers.append("IG_BID_ASK_UNAVAILABLE: geçerli bid/ask çifti yok.")
        fill = ask if analysis.decision == Decision.BUY else bid

    quote_age = None
    if execution.quote_timestamp is None:
        blockers.append("IG_QUOTE_TIME_UNAVAILABLE: IG fiyat zamanı doğrulanamadı.")
    else:
        quote_time = execution.quote_timestamp.astimezone(UTC)
        raw_quote_age = (now - quote_time).total_seconds()
        quote_age = max(0.0, raw_quote_age)
        if raw_quote_age < -5.0:
            blockers.append("IG_QUOTE_TIME_INVALID: fiyat zamanı gelecekte görünüyor.")
        if delayed_stream_manual:
            maximum_age = _env_float("IG_DELAYED_INDEX_STREAM_MAX_AGE_SEC", 15.0)
        elif fx_manual_m5:
            maximum_age = _env_float("FX_MANUAL_M5_MAX_AGE_SEC", 900.0)
        elif manual_m5:
            maximum_age = _env_float(
                "IG_DELAYED_INDEX_M5_MAX_AGE_SEC"
                if analysis.asset in _DELAYED_INDEX_M5_FALLBACK_ASSETS
                else "IG_DELAYED_COMMODITY_M5_MAX_AGE_SEC",
                900.0,
            )
        else:
            maximum_age = _env_float(
                "IG_LIVE_STREAM_MAX_AGE_SEC" if provider.casefold() == "ig_stream" else "IG_LIVE_REST_MAX_AGE_SEC",
                15.0 if provider.casefold() == "ig_stream" else 90.0,
            )
        if quote_age > maximum_age:
            blockers.append(f"IG_QUOTE_STALE: fiyat yaşı {quote_age:.1f} sn; sınır {maximum_age:.1f} sn.")

    actual_rr = None
    spread_to_stop = None
    stop_distance = None
    if fill is not None:
        if not idea.entry_low <= fill <= idea.entry_high:
            blockers.append(
                f"ENTRY_ZONE_MISSED: IG işlem fiyatı {fill:g}, giriş bandı {idea.entry_low:g}–{idea.entry_high:g} dışında."
            )
        stop_distance = abs(fill - idea.invalidation)
        reward = (
            float(idea.targets[0]) - fill
            if analysis.decision == Decision.BUY else fill - float(idea.targets[0])
        )
        stop_is_valid = (
            idea.invalidation < fill
            if analysis.decision == Decision.BUY else idea.invalidation > fill
        )
        if not stop_is_valid or stop_distance <= 0 or reward <= 0:
            blockers.append("LIVE_LEVELS_INVALID: IG fiyatına göre SL/TP yönü geçersiz.")
        else:
            actual_rr = reward / stop_distance
            minimum_rr = _number(getattr(analysis.trade_plan_validation, "minimum_rr", None)) or 1.5
            if actual_rr < minimum_rr:
                blockers.append(f"LIVE_RR_TOO_LOW: IG fiyatıyla RR {actual_rr:.2f}; minimum {minimum_rr:.2f}.")
            spread = _number(execution.spread)
            if not manual_reference and spread is not None and stop_distance > 0:
                spread_to_stop = spread / stop_distance
                maximum_ratio = _env_float("IG_MAX_SPREAD_TO_STOP_RATIO", 0.12)
                if spread_to_stop > maximum_ratio:
                    blockers.append(
                        f"IG_SPREAD_RISK: spread stop mesafesinin %{spread_to_stop * 100:.1f}'i; sınır %{maximum_ratio * 100:.1f}."
                    )

    details = {
        "provider": provider or "unknown",
        "source": source or "unknown",
        "bid": bid,
        "ask": ask,
        "fill_price": fill,
        "spread": execution.spread,
        "spread_bps": execution.spread_bps,
        "quote_timestamp": execution.quote_timestamp.isoformat() if execution.quote_timestamp else None,
        "quote_age_seconds": round(quote_age, 3) if quote_age is not None else None,
        "actual_rr": round(actual_rr, 4) if actual_rr is not None else None,
        "spread_to_stop": round(spread_to_stop, 4) if spread_to_stop is not None else None,
        "dealing_flag": execution.dealing_flag,
        "delayed_price": execution.delayed_price,
        "execution_mode": (
            "IG_DELAYED_STREAM_MANUAL_VERIFY" if delayed_stream_manual
            else "FX_CLOSED_M5_MANUAL_VERIFY" if fx_manual_m5
            else "IG_CLOSED_M5_MANUAL_VERIFY" if manual_m5
            else "IG_LIVE_BID_ASK"
        ),
        "live_price_verified": not manual_reference,
        "spread_verified": not manual_reference and execution.spread_is_acceptable is True,
        "manual_price_verification_required": manual_reference,
    }
    return LiveExecutionAssessment(
        not blockers, tuple(blockers), fill, actual_rr, quote_age, spread_to_stop, details,
    )


def _minimum_stop_atr(asset_class: AssetClass) -> float:
    return minimum_stop_atr(asset_class)


def _opposing_zone(analysis: MarketAnalysis) -> str | None:
    details = _opposing_zone_details(analysis)
    if details is None:
        return None
    return f"{details['timeframe']} {details['kind']}"


def _opposing_zone_details(analysis: MarketAnalysis) -> dict[str, object] | None:
    idea = analysis.trade_idea
    if idea is None:
        return None
    price = idea.reference_price if idea.reference_price is not None else (idea.entry_low + idea.entry_high) / 2.0
    opposing = {"resistance", "supply"} if analysis.decision == Decision.BUY else {"support", "demand"}
    for zone in analysis.zones:
        kind = str(getattr(zone, "kind", "")).casefold()
        if kind in opposing and float(zone.lower) <= price <= float(zone.upper):
            lower = float(zone.lower)
            upper = float(zone.upper)
            width = max(upper - lower, 0.0)
            penetration = price - lower if analysis.decision == Decision.BUY else upper - price
            setup_atr = _number(getattr(idea, "setup_atr", None))
            return {
                "label": str(getattr(zone, "label", "Karşıt bölge")),
                "timeframe": str(getattr(getattr(zone, "timeframe", None), "value", getattr(zone, "timeframe", "HTF"))),
                "kind": kind,
                "lower": lower,
                "upper": upper,
                "width": width,
                "reference_price": price,
                "penetration": max(0.0, penetration),
                "penetration_ratio": max(0.0, penetration) / width if width > 0 else 1.0,
                "penetration_atr": max(0.0, penetration) / setup_atr if setup_atr and setup_atr > 0 else None,
            }
    return None


def _opposing_zone_edge_ai_eligible(
    analysis: MarketAnalysis, zone: Mapping[str, object],
) -> bool:
    """Send only a shallow, strongly confirmed zone touch to mandatory AI review."""
    if not _env_bool("AI_OPPOSING_ZONE_EDGE_REVIEW_ENABLED", True):
        return False
    if analysis.setup_quality not in {SetupQuality.A, SetupQuality.A_PLUS}:
        return False
    context = analysis.review_context if isinstance(analysis.review_context, Mapping) else {}
    if str(context.get("confirmation_tier", "")) != "STRONG_CONFIRMATION":
        return False
    validation = analysis.trade_plan_validation
    if validation is None or not validation.is_valid or not validation.tp_rr_values:
        return False
    if float(validation.tp_rr_values[0]) + 1e-9 < float(validation.minimum_rr):
        return False
    ratio = _number(zone.get("penetration_ratio"))
    atr = _number(zone.get("penetration_atr"))
    return (
        ratio is not None
        and atr is not None
        and ratio <= _env_float("AI_OPPOSING_ZONE_EDGE_MAX_DEPTH_RATIO", 0.15)
        and atr <= _env_float("AI_OPPOSING_ZONE_EDGE_MAX_DEPTH_ATR", 0.15)
    )


def _confirmed_setup_watch_matches(
    analysis: MarketAnalysis, zone: Mapping[str, object],
) -> bool:
    if not _env_bool("SETUP_WATCH_RECHECK_ENABLED", True):
        return False
    if analysis.setup_quality not in {SetupQuality.A, SetupQuality.A_PLUS}:
        return False
    context = analysis.review_context if isinstance(analysis.review_context, Mapping) else {}
    if str(context.get("confirmation_tier", "")) != "STRONG_CONFIRMATION":
        return False
    validation = analysis.trade_plan_validation
    if validation is None or not validation.is_valid or not validation.tp_rr_values:
        return False
    if float(validation.tp_rr_values[0]) + 1e-9 < float(validation.minimum_rr):
        return False
    watches = context.get("confirmed_setup_watches", ())
    if not isinstance(watches, Sequence) or isinstance(watches, (str, bytes)):
        return False
    lower = _number(zone.get("lower"))
    upper = _number(zone.get("upper"))
    if lower is None or upper is None:
        return False
    for watch in watches:
        if not isinstance(watch, Mapping):
            continue
        if str(watch.get("direction")) != analysis.decision.value:
            continue
        watch_lower = _number(watch.get("zone_lower"))
        watch_upper = _number(watch.get("zone_upper"))
        if watch_lower is None or watch_upper is None:
            continue
        overlap = min(upper, watch_upper) - max(lower, watch_lower)
        tolerance = max(upper - lower, watch_upper - watch_lower) * 0.25
        if overlap >= -tolerance:
            return True
    return False


def _indicator(indicators: Sequence[object], name: str) -> Mapping[str, object]:
    for item in indicators:
        if isinstance(item, Mapping) and str(item.get("name")) == name:
            return item
    return {}



def _trend_direction_value(value: object) -> str:
    """Normalize review_context timeframe trend payloads.

    Production review_context stores each timeframe as an ``asdict`` payload
    (for example ``{"direction": "bullish", ...}``), while several older
    tests/fixtures use a plain string.  Safety gates must accept both forms;
    otherwise a fully aligned runtime setup is misread as an opaque dict and
    can never qualify for the controlled AI bridge.
    """
    if isinstance(value, Mapping):
        return _enum_value(value.get("direction"))
    return _enum_value(value)

def _enum_value(value: object) -> str:
    if isinstance(value, Enum):
        return str(value.value).casefold()
    return str(value or "").casefold()


def _number(value: object) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if isfinite(result) else None


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().casefold() in {"1", "true", "yes", "on"}
