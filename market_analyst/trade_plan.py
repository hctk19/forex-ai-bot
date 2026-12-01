"""Structure-first intraday trade planning with deterministic sanity gates."""

from __future__ import annotations

import logging
import os
from math import isfinite
from typing import Mapping, Sequence

from .assets import AssetClass, get_asset_profile
from .execution_distance import (
    MINIMUM_FX_STOP_PIPS, minimum_fx_stop_pips_for_atr,
    instrument_distance_unit,
    minimum_stop_atr,
)
from .models import (
    PriceZone, TargetBreakoutWatchPlan, Timeframe, TradeIdea,
    TradePlanValidation, TradeTarget,
)
from .multi_timeframe import TrendDirection


LOG = logging.getLogger("market_analyst.trade_plan")


FAR_STOP_REASON = (
    "Geçerli yapısal stop mevcut girişe göre fazla uzak; risk seviyesi "
    "intraday işlem için uygun değil."
)
TIGHT_STOP_REASON = (
    "Geçerli yapısal stop mevcut girişe göre gerçekçi olmayacak kadar yakın; "
    "intraday işlem için yeterli hareket payı bulunmuyor."
)
LOW_RR_REASON = "Gerçek karşıt bölge minimum risk/getiri oranını sağlamıyor."
NO_STOP_REASON = "M15/M5 üzerinde savunulabilir bir yapısal geçersizlik seviyesi bulunmuyor."
NO_TARGET_REASON = "Giriş yönünde savunulabilir gerçek bir karşıt bölge/hedef bulunmuyor."


def build_trade_plan(
    *,
    direction: TrendDirection,
    reference_price: float,
    reference_price_source: str,
    entry_zones: Sequence[PriceZone],
    target_zones: Sequence[PriceZone],
    setup_atr: float,
    minimum_rr: float,
    audit_symbol: str = "unknown",
    allow_isolated_m5_bypass: bool = False,
    confirmed_target_breakouts: Sequence[Mapping[str, object]] = (),
    scalp_target_mode: bool = False,
    allow_scalp_continuation_target: bool = False,
) -> tuple[TradeIdea | None, TradePlanValidation]:
    """Build levels from actual zones, then use ATR/RR only as validation."""
    configured_minimum_rr = float(minimum_rr)
    paper_reference = os.getenv("V3_REFERENCE_DEMO_ENABLED", "false").strip().lower() == "true"
    if paper_reference:
        from .market_groups import group_policy
        minimum_rr = max(configured_minimum_rr, group_policy(audit_symbol)['minimum_rr'])
        configured_minimum_rr = minimum_rr
    if scalp_target_mode and not paper_reference:
        try:
            scalp_rr_floor = max(1.0, float(os.getenv("SCALP_MIN_RR_FLOOR", "1.15")))
        except ValueError:
            scalp_rr_floor = 1.15
        minimum_rr = min(configured_minimum_rr, scalp_rr_floor)
        if minimum_rr + 1e-9 < configured_minimum_rr:
            LOG.info(
                "SCALP_DYNAMIC_RR | symbol=%s | configured_rr=%.2f | effective_rr=%.2f | "
                "policy=AI_LAST_MILE_REQUIRED",
                audit_symbol, configured_minimum_rr, minimum_rr,
            )
    if not _positive(reference_price) or not _positive(setup_atr):
        _log_target_summary(
            audit_symbol, direction, reference_price, reference_price_source,
            _raw_target_count(direction, reference_price, target_zones), 0,
            minimum_rr, None, None, "NO_TARGET",
            "INVALID_REFERENCE_OR_ATR",
        )
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr,
            "Kurulum ATR veya referans fiyatı geçerli değil.",
        )

    stop_zone = _nearest_stop_zone(direction, reference_price, entry_zones)
    if stop_zone is None:
        _log_target_summary(
            audit_symbol, direction, reference_price, reference_price_source,
            _raw_target_count(direction, reference_price, target_zones), 0,
            minimum_rr, None, None, "NO_TARGET", NO_STOP_REASON,
        )
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr, NO_STOP_REASON,
        )

    buffer = setup_atr * max(0.0, float(os.getenv("STOP_ATR_BUFFER_MULTIPLE", "0.20")))
    if direction == TrendDirection.BULLISH:
        stop = stop_zone.lower - buffer
        stop_is_directionally_valid = stop < reference_price
    else:
        stop = stop_zone.upper + buffer
        stop_is_directionally_valid = stop > reference_price
    if not _positive(stop) or not stop_is_directionally_valid:
        _log_target_summary(
            audit_symbol, direction, reference_price, reference_price_source,
            _raw_target_count(direction, reference_price, target_zones), 0,
            minimum_rr, None, None, "NO_TARGET",
            "INVALID_DIRECTIONAL_STOP",
        )
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr,
            "Yapısal stop girişin doğru tarafında sonlu ve pozitif bir fiyat üretmiyor.",
        )

    stop, safe_stop_note = _normalize_safe_stop(
        audit_symbol=audit_symbol,
        direction=direction,
        reference_price=reference_price,
        structural_stop=stop,
        setup_atr=setup_atr,
        stop_zone=stop_zone,
    )
    stop_distance = abs(reference_price - stop)
    stop_atr_multiple = stop_distance / setup_atr
    stop_percent = stop_distance / reference_price * 100
    _log_target_selection(
        audit_symbol, direction, reference_price, reference_price_source, setup_atr,
        minimum_rr, stop_zone, stop, stop_distance, stop_atr_multiple,
    )
    minimum_stop = max(0.0, float(os.getenv("MIN_STOP_ATR_MULTIPLE", "0.50")))
    maximum_stop = max(minimum_stop, float(os.getenv("MAX_STOP_ATR_MULTIPLE", "2.50")))
    if stop_atr_multiple > maximum_stop:
        _log_target_summary(
            audit_symbol, direction, reference_price, reference_price_source,
            _raw_target_count(direction, reference_price, target_zones), 0,
            minimum_rr, None, None, "NO_TARGET", FAR_STOP_REASON,
        )
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr, FAR_STOP_REASON,
            stop_distance, stop_atr_multiple, stop_percent,
        )
    if stop_atr_multiple < minimum_stop:
        _log_target_summary(
            audit_symbol, direction, reference_price, reference_price_source,
            _raw_target_count(direction, reference_price, target_zones), 0,
            minimum_rr, None, None, "NO_TARGET", TIGHT_STOP_REASON,
        )
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr, TIGHT_STOP_REASON,
            stop_distance, stop_atr_multiple, stop_percent,
        )

    candidates = _target_candidates(direction, reference_price, target_zones, setup_atr)
    continuation_target = None
    if not candidates and scalp_target_mode and allow_scalp_continuation_target:
        continuation_target = _scalp_continuation_target(
            direction=direction, reference_price=reference_price, setup_atr=setup_atr,
            stop_distance=stop_distance, minimum_rr=minimum_rr, candidates=(),
        )
    if not candidates and continuation_target is None:
        _log_target_summary(
            audit_symbol, direction, reference_price, reference_price_source,
            _raw_target_count(direction, reference_price, target_zones),
            len(candidates), minimum_rr, None, None,
            "NO_TARGET", NO_TARGET_REASON,
        )
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr, NO_TARGET_REASON,
            stop_distance, stop_atr_multiple, stop_percent,
        )

    selected_index = 0
    if continuation_target is not None:
        first_price = continuation_target
        first_zone = None
        first_rr = abs(first_price - reference_price) / stop_distance
    else:
        first_price, first_zone = candidates[selected_index]
        first_rr = abs(first_price - reference_price) / stop_distance
    selection_valid = True
    bypass_note = None
    bypassed_candidates: Sequence[tuple[float, PriceZone]] = ()
    scalp_context_notes: list[str] = []

    # Runtime scalp routing: M5/M15 are the only primary TP sources. H1/H4
    # remain visible as context/intermediate obstacles for AI and reporting,
    # but they do not become the scalp TP merely because they offer a large RR.
    if scalp_target_mode and continuation_target is None:
        scalp_selection = _scalp_primary_target_selection(
            candidates=candidates, reference_price=reference_price,
            setup_atr=setup_atr, stop_distance=stop_distance,
            minimum_rr=minimum_rr, allow_htf_bridge=allow_isolated_m5_bypass,
        )
        if scalp_selection is not None:
            scalp_index, selection_kind = scalp_selection
            selected_index = scalp_index
            bypassed_candidates = candidates[:selected_index]
            first_price, first_zone = candidates[selected_index]
            first_rr = abs(first_price - reference_price) / stop_distance
            if selection_kind == "HTF_BRIDGE":
                bypass_note = (
                    "SCALP_STRONG_SETUP_HTF_BRIDGE: güçlü MTF/teyit yetkisiyle yalnız "
                    "önündeki zayıf M5/M15 mikro engeller aşıldı; ilk gerçek H1/H4 "
                    f"engel final AI incelemesi için hedef olarak seçildi: {_zone_source(first_zone)}."
                )
            else:
                bypass_note = (
                    ("SCALP_MICRO_TARGET_BYPASS: " if selected_index > 0 else "SCALP_TARGET_ROUTING: ")
                    + "M5/M15 içindeki ilk savunulabilir minimum-RR "
                    + f"hedef seçildi: {_zone_source(first_zone)}."
                )
            context = _supporting_htf_context(
                candidates=candidates, selected_index=selected_index,
                reference_price=reference_price, stop_distance=stop_distance,
            )
            scalp_context_notes.extend(context)
            LOG.info(
                "SCALP_TARGET_SELECTION | symbol=%s | direction=%s | "
                "selected_timeframe=%s | selected_label=%s | selected_rr=%s | "
                "selection_kind=%s | bypassed_count=%s | htf_context_count=%s | result=PASS",
                audit_symbol, direction.value, first_zone.timeframe.value,
                first_zone.label, first_rr, selection_kind,
                len(bypassed_candidates), len(context),
            )
        else:
            continuation_target = (
                _scalp_continuation_target(
                    direction=direction, reference_price=reference_price, setup_atr=setup_atr,
                    stop_distance=stop_distance, minimum_rr=minimum_rr, candidates=candidates,
                )
                if allow_scalp_continuation_target else None
            )
            if continuation_target is not None:
                first_price = continuation_target
                first_zone = None
                first_rr = abs(first_price - reference_price) / stop_distance
                selection_valid = True
                bypassed_candidates = tuple(
                    item for item in candidates
                    if abs(item[0] - reference_price) < abs(first_price - reference_price)
                    and item[1].timeframe in {Timeframe.M5, Timeframe.M15}
                )
                scalp_context_notes.extend(
                    _supporting_htf_context_to_price(
                        candidates=candidates, target_price=first_price,
                        reference_price=reference_price, stop_distance=stop_distance,
                    )
                )
                bypass_note = (
                    "SCALP_CONTINUATION_TARGET: güçlü M5/M15 trend + güçlü teyit altında, "
                    "minimum RR içinde yalnızca zayıf mikro engeller bulunduğu için "
                    "deterministik risk/ATR continuation hedefi kullanıldı; final AI ve canlı "
                    "execution onayı zorunludur."
                )
                LOG.info(
                    "SCALP_CONTINUATION_TARGET | symbol=%s | direction=%s | target_price=%s | "
                    "target_rr=%.2f | target_atr=%.2f | bypassed_micro=%s | result=PASS",
                    audit_symbol, direction.value, first_price, first_rr,
                    abs(first_price-reference_price)/setup_atr, len(bypassed_candidates),
                )
            else:
                selection_valid = False
                first_rr = 0.0
                LOG.info(
                    "SCALP_TARGET_SELECTION | symbol=%s | direction=%s | "
                    "selected_timeframe=none | selected_rr=0 | result=NO_DEFENDABLE_SCALP_TARGET",
                    audit_symbol, direction.value,
                )

    confirmed_watch_index = None if (scalp_target_mode or continuation_target is not None) else _confirmed_target_breakout_index(
        direction=direction, candidates=candidates,
        confirmed_watches=confirmed_target_breakouts,
    )
    if confirmed_watch_index is not None:
        selected_index = confirmed_watch_index
        bypassed_candidates = candidates[:selected_index]
        first_price, first_zone = candidates[selected_index]
        first_rr = abs(first_price - reference_price) / stop_distance
        bypass_note = (
            "Yakın karşıt bölge iki kapanış ve ayrı retest ile kırılmış "
            "olarak doğrulandı; işlem planı sonraki gerçek hedefe taşındı."
        )
        LOG.info(
            "TARGET_BREAKOUT_RETEST_BYPASS | symbol=%s | direction=%s | "
            "bypassed_timeframe=%s | bypassed_label=%s | "
            "selected_timeframe=%s | selected_label=%s | selected_rr=%s | "
            "minimum_rr=%s | result=PASS",
            audit_symbol, direction.value,
            candidates[0][1].timeframe.value, candidates[0][1].label,
            first_zone.timeframe.value, first_zone.label, first_rr, minimum_rr,
        )
    if first_rr < minimum_rr and confirmed_watch_index is None and not scalp_target_mode:
        bypass_index = _isolated_micro_target_bypass_index(
            candidates=candidates,
            all_zones=target_zones,
            reference_price=reference_price,
            setup_atr=setup_atr,
            stop_distance=stop_distance,
            minimum_rr=minimum_rr,
            enabled=allow_isolated_m5_bypass,
        )
        if bypass_index is not None:
            selected_index = bypass_index
            selected_price, selected_zone = candidates[selected_index]
            selected_rr = abs(selected_price - reference_price) / stop_distance
            bypassed_candidates = candidates[:selected_index]
            bypassed_sources = ", ".join(
                _zone_source(zone) for _, zone in bypassed_candidates
            )
            bypass_note = (
                "Zayıf M5 mikro-bölgesi/kümesi veya M15 mikro-bölgesi, yalnızca güçlü trend/teyit "
                f"yetkisiyle aşıldı: {bypassed_sources}; "
                f"doğrulanan ilk üst-zaman hedefi: {_zone_source(selected_zone)}."
            )
            LOG.info(
                "TARGET_MICRO_ZONE_BYPASS | symbol=%s | direction=%s | "
                "bypassed_count=%s | bypassed_timeframes=%s | "
                "bypassed_labels=%s | bypassed_rr_values=%s | "
                "selected_timeframe=%s | selected_label=%s | selected_rr=%s | "
                "minimum_rr=%s | result=PASS",
                audit_symbol, direction.value, len(bypassed_candidates),
                ",".join(zone.timeframe.value for _, zone in bypassed_candidates),
                ",".join(zone.label for _, zone in bypassed_candidates),
                ",".join(
                    str(abs(price - reference_price) / stop_distance)
                    for price, _ in bypassed_candidates
                ),
                selected_zone.timeframe.value,
                selected_zone.label, selected_rr, minimum_rr,
            )
            first_price, first_zone, first_rr = (
                selected_price, selected_zone, selected_rr,
            )

    _log_target_candidates(
        audit_symbol, direction, reference_price, setup_atr, stop_distance,
        target_zones, candidates,
        selected_candidate=(candidates[selected_index] if selection_valid and continuation_target is None and candidates else None),
        bypassed_candidates=bypassed_candidates,
    )
    if (not selection_valid and first_zone.timeframe in {Timeframe.M5, Timeframe.M15}
            and abs(first_price - reference_price) / stop_distance < minimum_rr):
        first_rr = abs(first_price - reference_price) / stop_distance
    elif not selection_valid:
        reason = NO_TARGET_REASON
        _log_target_summary(audit_symbol, direction, reference_price, reference_price_source,
                            _raw_target_count(direction, reference_price, target_zones),
                            len(candidates), minimum_rr, None, None, "NO_SCALP_TARGET", reason,
                            selected_rr=None)
        watch = _target_breakout_watch_plan(direction=direction, candidates=candidates[selected_index:],
            reference_price=reference_price, setup_atr=setup_atr, stop_distance=stop_distance,
            minimum_rr=minimum_rr, scalp_only=True)
        return None, _invalid(reference_price, reference_price_source, setup_atr, minimum_rr,
                              reason, stop_distance, stop_atr_multiple, stop_percent,
                              target_breakout_watch=watch)
    if first_rr < minimum_rr:
        watch = _target_breakout_watch_plan(
            candidates=candidates[selected_index:], reference_price=reference_price,
            setup_atr=setup_atr, stop_distance=stop_distance,
            minimum_rr=minimum_rr, scalp_only=scalp_target_mode,
        )
        _log_target_summary(
            audit_symbol, direction, reference_price, reference_price_source,
            _raw_target_count(direction, reference_price, target_zones),
            len(candidates), minimum_rr, first_price,
            first_zone, "MIN_RR_BLOCK",
            LOW_RR_REASON, selected_rr=first_rr,
        )
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr, LOW_RR_REASON,
            stop_distance, stop_atr_multiple, stop_percent, (first_rr,),
            ((f"En yakın karşıt bölge: {_zone_source(first_zone)}",) if first_zone is not None else ()),
            target_breakout_watch=watch,
        )

    if continuation_target is not None:
        target_details = (
            TradeTarget(
                target_price=continuation_target,
                rr=abs(continuation_target - reference_price) / stop_distance,
                distance=abs(continuation_target - reference_price),
                atr_multiple=abs(continuation_target - reference_price) / setup_atr,
                source_zone="M5/M15 trend-continuation projection",
                rationale="TP1: güçlü scalp trendinde bariyersiz continuation hedefi",
            ),
        )
    else:
        selected_candidates = candidates[selected_index:]
        if scalp_target_mode:
            if first_zone.timeframe in {Timeframe.H1, Timeframe.H4}:
                selected_candidates = [
                    candidates[selected_index],
                    *[
                        item for item in candidates[selected_index + 1:]
                        if item[1].timeframe in {Timeframe.M5, Timeframe.M15}
                    ],
                ]
            else:
                selected_candidates = [
                    item for item in selected_candidates
                    if item[1].timeframe in {Timeframe.M5, Timeframe.M15}
                ]
        target_details = tuple(
            TradeTarget(
                target_price=price,
                rr=abs(price - reference_price) / stop_distance,
                distance=abs(price - reference_price),
                atr_multiple=abs(price - reference_price) / setup_atr,
                source_zone=_zone_source(zone),
                rationale=f"TP{index}: {_zone_source(zone)}",
            )
            for index, (price, zone) in enumerate(selected_candidates[:3], 1)
        )
    targets = tuple(item.target_price for item in target_details)
    validation = TradePlanValidation(
        True, reference_price, reference_price_source, setup_atr,
        stop_distance, stop_atr_multiple, stop_percent, minimum_rr,
        tuple(item.rr for item in target_details), (),
        (
            f"Stop kaynağı: {_zone_source(stop_zone)}",
            *((f"SCALP_DYNAMIC_RR: profil {configured_minimum_rr:.2f}; efektif scalp tabanı {minimum_rr:.2f}; final AI + canlı execution zorunlu.",) if scalp_target_mode and minimum_rr + 1e-9 < configured_minimum_rr else ()),
            *((safe_stop_note,) if safe_stop_note else ()),
            *((bypass_note,) if bypass_note else ()),
            *tuple(scalp_context_notes),
            *(f"Hedef kaynağı: {item.source_zone}" for item in target_details),
        ),
    )
    _log_target_summary(
        audit_symbol, direction, reference_price, reference_price_source,
        _raw_target_count(direction, reference_price, target_zones),
        len(candidates), minimum_rr, first_price,
        first_zone, "PASS", "TARGET_VALIDATED",
        selected_rr=first_rr,
    )
    entry_half_width = setup_atr * 0.05
    idea = TradeIdea(
        reference_price - entry_half_width,
        reference_price + entry_half_width,
        stop,
        targets,
        (
            "Stop, M15/M5 yapısal geçersizlik seviyesi ve ATR tamponıyla "
            "belirlenmiştir; manuel yürütme için gereken güvenli minimum mesafe "
            "yapının dışına doğru uygulanmış ve RR yeniden doğrulanmıştır; seviyeler "
            "broker üzerinde doğrulanmalıdır."
            if safe_stop_note else
            "Stop, M15/M5 yapısal geçersizlik seviyesi ve ATR tamponıyla "
            "belirlenmiştir; seviyeler broker üzerinde doğrulanmalıdır."
        ),
        tuple(item.rationale for item in target_details),
        reference_price,
        reference_price_source,
        setup_atr,
        target_details,
    )
    return idea, validation


def _normalize_safe_stop(
    *, audit_symbol: str, direction: TrendDirection, reference_price: float,
    structural_stop: float, setup_atr: float, stop_zone: PriceZone,
) -> tuple[float, str | None]:
    """Widen a real structural stop to the final strict-safety floor.

    The stop is only moved farther beyond the already validated invalidation
    zone.  Targets are not moved; the caller recomputes every RR value from
    the widened risk distance and blocks the plan when minimum RR no longer
    holds.  This removes the starvation bug without allowing a tight stop to
    bypass the execution-distance gate.
    """
    enabled = os.getenv(
        "SAFE_STOP_NORMALIZATION_ENABLED",
        os.getenv("SAFE_FX_STOP_NORMALIZATION_ENABLED", "true"),
    )
    if enabled.strip().lower() != "true":
        return structural_stop, None
    try:
        profile = get_asset_profile(audit_symbol)
    except (KeyError, ValueError):
        return structural_stop, None
    unit_size, unit = instrument_distance_unit(audit_symbol, profile)
    required_distance = minimum_stop_atr(profile.asset_class) * setup_atr
    if profile.asset_class == AssetClass.FOREX:
        adaptive_pips = minimum_fx_stop_pips_for_atr(audit_symbol, setup_atr)
        required_distance = max(adaptive_pips * unit_size, required_distance)
    original_distance = abs(reference_price - structural_stop)
    if original_distance + max(1e-12, reference_price * 1e-12) >= required_distance:
        return structural_stop, None
    normalized_stop = (
        reference_price - required_distance
        if direction == TrendDirection.BULLISH
        else reference_price + required_distance
    )
    if not _positive(normalized_stop):
        return structural_stop, None
    original_units = original_distance / unit_size
    normalized_units = required_distance / unit_size
    note = (
        "Yapısal stop manuel yürütme güvenliği için yapının dışına genişletildi: "
        f"{original_units:.2f} {unit} / {original_distance / setup_atr:.2f} ATR -> "
        f"{normalized_units:.2f} {unit} / {required_distance / setup_atr:.2f} ATR; "
        "hedefler korunarak gerçek RR yeniden hesaplandı."
    )
    LOG.info(
        "EXECUTION_SAFE_STOP_NORMALIZATION | symbol=%s | direction=%s | "
        "zone_timeframe=%s | zone_label=%s | original_stop=%s | "
        "normalized_stop=%s | original_distance_%s=%s | "
        "normalized_distance_%s=%s | original_distance_atr=%s | "
        "normalized_distance_atr=%s | result=APPLIED",
        audit_symbol, direction.value, stop_zone.timeframe.value,
        stop_zone.label, structural_stop, normalized_stop,
        unit, original_units, unit, normalized_units,
        original_distance / setup_atr, required_distance / setup_atr,
    )
    return normalized_stop, note


def _nearest_stop_zone(
    direction: TrendDirection, reference_price: float, zones: Sequence[PriceZone],
) -> PriceZone | None:
    if direction == TrendDirection.BULLISH:
        supports = [
            zone for zone in zones
            if zone.kind == "support" and zone.upper < reference_price
        ]
        return max(supports, key=lambda zone: zone.upper, default=None)
    resistances = [
        zone for zone in zones
        if zone.kind == "resistance" and zone.lower > reference_price
    ]
    return min(resistances, key=lambda zone: zone.lower, default=None)


def _target_candidates(
    direction: TrendDirection, reference_price: float,
    zones: Sequence[PriceZone], setup_atr: float,
) -> list[tuple[float, PriceZone]]:
    if direction == TrendDirection.BULLISH:
        raw = sorted(
            (
                (zone.lower, zone) for zone in zones
                if zone.kind == "resistance" and zone.lower > reference_price
                and not _confirmed_role_reversal_invalidates(zone, zones, direction)
            ),
            key=lambda item: item[0],
        )
    else:
        raw = sorted(
            (
                (zone.upper, zone) for zone in zones
                if zone.kind == "support" and zone.upper < reference_price
                and not _confirmed_role_reversal_invalidates(zone, zones, direction)
            ),
            key=lambda item: item[0], reverse=True,
        )
    result: list[tuple[float, PriceZone]] = []
    minimum_separation = setup_atr * 0.10
    for price, zone in raw:
        if not _positive(price):
            continue
        if result and abs(price - result[-1][0]) < minimum_separation:
            if zone.strength > result[-1][1].strength:
                result[-1] = (price, zone)
            continue
        result.append((price, zone))
    return result


def _confirmed_role_reversal_invalidates(
    zone: PriceZone, zones: Sequence[PriceZone], direction: TrendDirection,
) -> bool:
    """Drop only a pivot proven broken and retested on the setup side.

    ``market_structure`` emits a role-reversal zone only after two completed
    closes beyond the pivot and a separate recent retest that holds. Matching
    that zone back to the original pivot lets target routing use the next real
    barrier without pretending unbroken support/resistance does not exist.
    """

    if direction == TrendDirection.BULLISH:
        if zone.kind != "resistance" or zone.label != "Pivot direnç":
            return False
        reversal_kind = "support"
        reversal_label = "Kırılmış pivot retest desteği"
    else:
        if zone.kind != "support" or zone.label != "Pivot destek":
            return False
        reversal_kind = "resistance"
        reversal_label = "Kırılmış pivot retest direnci"
    tolerance = max(1e-12, abs(zone.upper - zone.lower) * 0.05)
    return any(
        candidate is not zone
        and candidate.timeframe == zone.timeframe
        and candidate.kind == reversal_kind
        and candidate.label == reversal_label
        and abs(candidate.lower - zone.lower) <= tolerance
        and abs(candidate.upper - zone.upper) <= tolerance
        for candidate in zones
    )


def _isolated_micro_target_bypass_index(
    *, candidates: Sequence[tuple[float, PriceZone]],
    all_zones: Sequence[PriceZone], reference_price: float, setup_atr: float,
    stop_distance: float, minimum_rr: float, enabled: bool,
) -> int | None:
    """Authorize a weak, very-near micro barrier when the next structural target is valid.

    This is deliberately conservative: at most two M5 barriers may be bypassed,
    or exactly one M15 barrier.  H1/H4/D1/W1 barriers are never skipped.  The
    immediately following higher-timeframe target must satisfy the unchanged
    configured minimum RR, and nearby same-side confluence cancels the bypass.
    """

    if (
        not enabled or len(candidates) < 2 or not _positive(stop_distance)
        or not _positive(setup_atr)
    ):
        return None
    first_price, first_zone = candidates[0]
    if first_zone.timeframe not in {Timeframe.M5, Timeframe.M15}:
        return None
    maximum_strength = max(
        0, min(100, int(os.getenv("TARGET_M5_BYPASS_MAX_STRENGTH", "65"))),
    )
    if first_zone.strength > maximum_strength:
        return None
    maximum_distance_atr = max(
        0.0, float(os.getenv("TARGET_M5_BYPASS_MAX_DISTANCE_ATR", "0.65")),
    )
    if abs(first_price - reference_price) / setup_atr > maximum_distance_atr:
        return None

    # Treat only a compact M5/M15 cluster as micro structure.  We may skip
    # several nearby low-timeframe pivots, but never an H1/H4/D1/W1 barrier.
    # This prevents the old failure mode where a stack of tiny intraday pivots
    # forced RR=0.05 while a valid higher-timeframe target existed, without
    # inventing RR through a genuine structural obstacle.
    cluster_maximum_distance_atr = max(
        0.0,
        float(os.getenv("TARGET_MICRO_CLUSTER_MAX_DISTANCE_ATR", "0.80")),
    )
    max_micro_zones = max(1, int(os.getenv("TARGET_MICRO_CLUSTER_MAX_ZONES", "2")))
    bypass_count = 0
    for price, zone in candidates:
        if bypass_count >= max_micro_zones:
            break
        if zone.timeframe not in {Timeframe.M5, Timeframe.M15}:
            break
        if zone.strength > maximum_strength:
            break
        if abs(price - reference_price) / setup_atr > cluster_maximum_distance_atr:
            break
        bypass_count += 1

    if bypass_count == 0 or len(candidates) <= bypass_count:
        return None
    next_price, next_zone = candidates[bypass_count]
    # A genuine higher-timeframe barrier is authoritative.  If we bypassed
    # only M5 noise, an M15 target may be selected.  Once an M15 barrier itself
    # is bypassed, the next selected target must be H1 or higher.
    bypassed_timeframes = {zone.timeframe for _, zone in candidates[:bypass_count]}
    allowed_next = (
        {Timeframe.M15, Timeframe.H1, Timeframe.H4, Timeframe.DAILY, Timeframe.WEEKLY}
        if Timeframe.M15 not in bypassed_timeframes
        else {Timeframe.H1, Timeframe.H4, Timeframe.DAILY, Timeframe.WEEKLY}
    )
    if next_zone.timeframe not in allowed_next:
        return None
    next_rr = abs(next_price - reference_price) / stop_distance
    if next_rr < minimum_rr:
        return None
    confluence_distance = setup_atr * max(
        0.0, float(os.getenv("TARGET_M5_BYPASS_CONFLUENCE_ATR", "0.10")),
    )
    bypassed_zones = tuple(zone for _, zone in candidates[:bypass_count])
    for zone in all_zones:
        if any(zone is bypassed for bypassed in bypassed_zones):
            continue
        if zone.kind != first_zone.kind:
            continue
        if any(
            _zone_gap(bypassed, zone) <= confluence_distance
            for bypassed in bypassed_zones
        ):
            return None
    return bypass_count


def _scalp_primary_target_selection(
    *, candidates: Sequence[tuple[float, PriceZone]], reference_price: float,
    setup_atr: float, stop_distance: float, minimum_rr: float,
    allow_htf_bridge: bool = False,
) -> tuple[int, str] | None:
    """Select a real M5/M15 scalp target; keep H1/H4 as context only.

    The bot is a scalp/intraday engine.  H1/H4 zones can warn the final AI
    reviewer about intermediate resistance/support, but they must not become
    the primary TP and they must not stop the search for a later valid M5/M15
    structural target.  Low-timeframe barriers remain authoritative unless a
    strong setup explicitly allows a controlled micro bypass.
    """
    if not _positive(stop_distance) or not _positive(setup_atr):
        return None
    micro_strength = max(0, min(100, int(os.getenv("SCALP_MICRO_MAX_STRENGTH", "65"))))
    base_micro_distance_atr = max(0.0, float(os.getenv("SCALP_MICRO_MAX_DISTANCE_ATR", "1.10")))
    strong_micro_distance_atr = max(
        base_micro_distance_atr,
        float(os.getenv("SCALP_STRONG_SETUP_MICRO_MAX_DISTANCE_ATR", "1.30")),
    )
    micro_distance_atr = strong_micro_distance_atr if allow_htf_bridge else base_micro_distance_atr
    max_micro = max(1, int(os.getenv("SCALP_STRONG_SETUP_MAX_MICRO_BYPASS", "4")))
    bypassed_low_tf = 0

    for index, (price, zone) in enumerate(candidates):
        rr = abs(price - reference_price) / stop_distance
        distance_atr = abs(price - reference_price) / setup_atr

        if zone.timeframe in {Timeframe.H1, Timeframe.H4, Timeframe.DAILY, Timeframe.WEEKLY}:
            # Higher timeframes are context for this scalp engine.  Do not
            # promote them to TP and do not let them terminate the M5/M15
            # target search.  Any such zone before the selected scalp TP is
            # surfaced to AI/reporting by _supporting_htf_context().
            continue

        if zone.timeframe not in {Timeframe.M5, Timeframe.M15}:
            continue

        if rr >= minimum_rr:
            return index, "LOW_TF"

        # Sub-minimum M5/M15 pivots with ordinary strength are micro structure,
        # not automatic TP walls.  The old code stopped searching merely because
        # a strength=65 pivot sat slightly beyond ~1.1 ATR, which caused valid
        # 1.15R+ targets later in the same M5/M15 structure to be ignored.
        # Only genuinely strong low-TF barriers remain authoritative hard stops.
        hard_barrier_strength = max(
            micro_strength + 1,
            min(100, int(os.getenv("SCALP_MICRO_HARD_BLOCK_STRENGTH", "70"))),
        )
        if zone.strength >= hard_barrier_strength:
            # A confirmed broken-pivot/retest zone is frequently emitted with
            # strength=75 even though price has already broken that structure.
            # Treat it as bypassable only for the existing strong-setup
            # authorization path; ordinary pivots or non-retest strength>=70
            # remain authoritative barriers.
            label = str(getattr(zone, "label", "")).casefold()
            retest_barrier = (
                "kırılmış pivot retest" in label
                or "broken pivot retest" in label
            )
            retest_max_atr = max(0.0, float(os.getenv(
                "SCALP_STRONG_RETEST_BYPASS_MAX_DISTANCE_ATR", "1.20"
            )))
            if not (
                allow_htf_bridge
                and retest_barrier
                and distance_atr <= retest_max_atr
            ):
                return None
        bypassed_low_tf += 1
        # Strong pre-authorized setups keep the tighter cap. Normal scalp setups
        # may inspect a few more ordinary pivots so the selector can reach the
        # first genuinely valid M5/M15 target instead of failing early.
        normal_max_micro = max(
            max_micro, int(os.getenv("SCALP_NORMAL_MAX_MICRO_BYPASS", "8"))
        )
        allowed_micro = max_micro if allow_htf_bridge else normal_max_micro
        if bypassed_low_tf > allowed_micro:
            return None
    return None


def _scalp_continuation_target(
    *, direction: TrendDirection, reference_price: float, setup_atr: float,
    stop_distance: float, minimum_rr: float,
    candidates: Sequence[tuple[float, PriceZone]],
) -> float | None:
    """Create a bounded continuation TP only for a pre-authorized strong scalp setup.

    This is not allowed to jump a meaningful M5/M15 barrier.  The caller only
    enables it after strict/approved scalp trend, strong confirmation and
    momentum checks.  The final AI and live execution gates still run.
    """
    if not (_positive(reference_price) and _positive(setup_atr) and _positive(stop_distance)):
        return None
    try:
        rr_buffer = max(0.0, float(os.getenv("SCALP_CONTINUATION_RR_BUFFER", "0.05")))
        max_target_atr = max(1.0, float(os.getenv("SCALP_CONTINUATION_MAX_TARGET_ATR", "2.20")))
        max_micro_strength = max(0, min(100, int(os.getenv("SCALP_CONTINUATION_MAX_MICRO_STRENGTH", "65"))))
    except (TypeError, ValueError):
        rr_buffer, max_target_atr, max_micro_strength = 0.05, 2.20, 65
    target_rr = minimum_rr + rr_buffer
    target_distance = target_rr * stop_distance
    if target_distance / setup_atr > max_target_atr:
        return None
    target_price = (
        reference_price + target_distance
        if direction == TrendDirection.BULLISH
        else reference_price - target_distance
    )
    if not _positive(target_price):
        return None
    for price, zone in candidates:
        if zone.timeframe not in {Timeframe.M5, Timeframe.M15}:
            continue
        between = (
            reference_price < price < target_price
            if direction == TrendDirection.BULLISH
            else target_price < price < reference_price
        )
        if between and zone.strength > max_micro_strength:
            return None
    return target_price


def _supporting_htf_context_to_price(
    *, candidates: Sequence[tuple[float, PriceZone]], target_price: float,
    reference_price: float, stop_distance: float,
) -> list[str]:
    notes: list[str] = []
    lower, upper = sorted((reference_price, target_price))
    for price, zone in candidates:
        if zone.timeframe not in {Timeframe.H1, Timeframe.H4}:
            continue
        if not (lower < price < upper):
            continue
        rr = abs(price - reference_price) / stop_distance if stop_distance > 0 else 0.0
        notes.append(
            "SCALP_HTF_SUPPORT_CONTEXT: "
            f"{_zone_source(zone)} continuation TP öncesi bağlam/ara engel; RR-konumu={rr:.2f}. "
            "Final AI ve canlı execution değerlendirmesinde dikkate alınmalıdır."
        )
    return notes


def _supporting_htf_context(
    *, candidates: Sequence[tuple[float, PriceZone]], selected_index: int,
    reference_price: float, stop_distance: float,
) -> list[str]:
    """Describe H1/H4 barriers before the scalp TP without promoting them to TP."""
    notes: list[str] = []
    for price, zone in candidates[:selected_index]:
        if zone.timeframe not in {Timeframe.H1, Timeframe.H4}:
            continue
        rr = abs(price - reference_price) / stop_distance if stop_distance > 0 else 0.0
        notes.append(
            "SCALP_HTF_SUPPORT_CONTEXT: "
            f"{_zone_source(zone)} ara engel/bağlam; RR-konumu={rr:.2f}. "
            "TP kaynağı değildir, AI ve yürütme değerlendirmesinde destekleyici kanıttır."
        )
    return notes


def _confirmed_target_breakout_index(
    *, direction: TrendDirection, candidates: Sequence[tuple[float, PriceZone]],
    confirmed_watches: Sequence[Mapping[str, object]],
) -> int | None:
    """Retire exactly one watched barrier; later barriers remain authoritative."""
    if len(candidates) < 2:
        return None
    _, first_zone = candidates[0]
    expected_direction = "BUY" if direction == TrendDirection.BULLISH else "SELL"
    for watch in confirmed_watches:
        if not isinstance(watch, Mapping):
            continue
        try:
            lower = float(watch.get("zone_lower"))
            upper = float(watch.get("zone_upper"))
        except (TypeError, ValueError):
            continue
        if str(watch.get("direction")) != expected_direction:
            continue
        if str(watch.get("zone_timeframe")) != first_zone.timeframe.value:
            continue
        if str(watch.get("zone_kind")) != first_zone.kind:
            continue
        tolerance = max(1e-12, first_zone.upper - first_zone.lower) * 0.25
        if min(upper, first_zone.upper) - max(lower, first_zone.lower) >= -tolerance:
            return 1
    return None


def _target_breakout_watch_plan(
    *, candidates: Sequence[tuple[float, PriceZone]], reference_price: float,
    setup_atr: float, stop_distance: float, minimum_rr: float,
    scalp_only: bool = False,
) -> TargetBreakoutWatchPlan | None:
    """Describe a near micro barrier only when a farther valid target exists."""
    if len(candidates) < 2 or setup_atr <= 0 or stop_distance <= 0:
        return None
    first_price, first_zone = candidates[0]
    if first_zone.timeframe not in {Timeframe.M5, Timeframe.M15}:
        return None
    max_strength = max(
        0, min(100, int(os.getenv("TARGET_BREAKOUT_WATCH_MAX_STRENGTH", "65"))),
    )
    role_retest = first_zone.label.startswith("Kırılmış pivot retest")
    if first_zone.strength > (75 if role_retest else max_strength):
        return None
    max_distance_atr = max(
        0.0, float(os.getenv("TARGET_BREAKOUT_WATCH_MAX_DISTANCE_ATR", "0.80")),
    )
    if abs(first_price - reference_price) / setup_atr > max_distance_atr:
        return None
    farther = next(
        (
            (price, zone, abs(price - reference_price) / stop_distance)
            for price, zone in candidates[1:]
            if abs(price - reference_price) / stop_distance >= minimum_rr
            and (not scalp_only or zone.timeframe in {Timeframe.M5, Timeframe.M15})
        ),
        None,
    )
    if farther is None:
        return None
    farther_price, _, farther_rr = farther
    buffer = setup_atr * max(
        0.0, float(os.getenv("TARGET_BREAKOUT_WATCH_BUFFER_ATR", "0.10")),
    )
    return TargetBreakoutWatchPlan(
        first_zone.lower, first_zone.upper, first_zone.timeframe,
        first_zone.label, first_zone.kind, first_zone.strength, buffer,
        farther_price, farther_rr,
    )


def _zone_gap(left: PriceZone, right: PriceZone) -> float:
    if left.upper < right.lower:
        return right.lower - left.upper
    if right.upper < left.lower:
        return left.lower - right.upper
    return 0.0


def _raw_target_candidates(
    direction: TrendDirection, reference_price: float,
    zones: Sequence[PriceZone],
) -> list[tuple[float, PriceZone]]:
    if direction == TrendDirection.BULLISH:
        return sorted(
            ((zone.lower, zone) for zone in zones if zone.kind == "resistance" and zone.lower > reference_price),
            key=lambda item: item[0],
        )
    return sorted(
        ((zone.upper, zone) for zone in zones if zone.kind == "support" and zone.upper < reference_price),
        key=lambda item: item[0], reverse=True,
    )


def _raw_target_count(
    direction: TrendDirection, reference_price: float, zones: Sequence[PriceZone],
) -> int:
    return len(_raw_target_candidates(direction, reference_price, zones))


def _log_target_selection(
    symbol, direction, reference_price, reference_source, setup_atr, minimum_rr,
    stop_zone, stop_price, stop_distance, stop_distance_atr,
) -> None:
    LOG.info(
        "TARGET_SELECTION_AUDIT | symbol=%s | direction=%s | "
        "reference_price=%s | reference_source=%s | setup_atr=%s | minimum_rr=%s | "
        "stop_zone_timeframe=%s | stop_zone_label=%s | stop_zone_kind=%s | "
        "stop_zone_lower=%s | stop_zone_upper=%s | stop_zone_strength=%s | "
        "stop_price=%s | stop_distance=%s | stop_distance_atr=%s",
        symbol, direction.value, reference_price, reference_source, setup_atr, minimum_rr,
        stop_zone.timeframe.value, stop_zone.label, stop_zone.kind,
        stop_zone.lower, stop_zone.upper, stop_zone.strength,
        stop_price, stop_distance, stop_distance_atr,
    )


def _log_target_candidates(
    symbol, direction, reference_price, setup_atr, stop_distance, raw_zones,
    candidates, *, selected_candidate=None, bypassed_candidates=(),
) -> None:
    raw = _raw_target_candidates(direction, reference_price, raw_zones)
    for rank, (price, zone) in enumerate(raw, 1):
        present = any(
            candidate_zone is zone and candidate_price == price
            for candidate_price, candidate_zone in candidates
        )
        selected = bool(
            selected_candidate is not None
            and selected_candidate[1] is zone and selected_candidate[0] == price
        )
        bypassed = bool(
            any(
                candidate_zone is zone and candidate_price == price
                for candidate_price, candidate_zone in bypassed_candidates
            )
        )
        valid_price = _positive(price)
        deduplicated = bool(valid_price and not present)
        reason = (
            "SELECTED_VALIDATED_TARGET" if selected
            else "BYPASSED_M5_MICRO_ZONE_OR_CLUSTER" if bypassed
            else "ELIGIBLE_NOT_SELECTED" if present
            else "CONFIRMED_BREAKOUT_RETEST_INVALIDATED"
            if _confirmed_role_reversal_invalidates(zone, raw_zones, direction)
            else "DEDUPLICATED_OVERLAP" if deduplicated
            else "INELIGIBLE_NON_POSITIVE_PRICE"
        )
        distance = abs(price - reference_price) if valid_price else 0.0
        LOG.info(
            "TARGET_CANDIDATE_AUDIT | symbol=%s | rank=%s | "
            "timeframe=%s | label=%s | kind=%s | strength=%s | zone_lower=%s | "
            "zone_upper=%s | target_price=%s | distance=%s | distance_atr=%s | "
            "candidate_rr=%s | selected=%s | deduplicated=%s | decision_reason=%s",
            symbol, rank, zone.timeframe.value, zone.label, zone.kind, zone.strength,
            zone.lower, zone.upper, price, distance,
            distance / setup_atr if setup_atr else 0.0,
            distance / stop_distance if stop_distance else 0.0,
            str(selected).lower(), str(deduplicated).lower(), reason,
        )


def _log_target_summary(
    symbol, direction, reference_price, reference_source, raw_zone_count,
    eligible_candidate_count, minimum_rr,
    selected_price, selected_zone, result, reason, *, selected_rr=0.0,
) -> None:
    LOG.info(
        "TARGET_SELECTION_SUMMARY | symbol=%s | direction=%s | "
        "raw_zone_count=%s | eligible_candidate_count=%s | selected_timeframe=%s | "
        "selected_label=%s | selected_target_price=%s | selected_rr=%s | "
        "minimum_rr=%s | result=%s | reason=%s | reference_source=%s",
        symbol, direction.value, raw_zone_count, eligible_candidate_count,
        selected_zone.timeframe.value if selected_zone is not None else "none",
        selected_zone.label if selected_zone is not None else "none",
        selected_price if selected_price is not None else "none", selected_rr,
        minimum_rr, result, reason, reference_source,
    )


def _zone_source(zone: PriceZone) -> str:
    timeframe = {
        "1w": "Weekly", "1d": "Daily", "4h": "H4",
        "1h": "H1", "15m": "M15", "5m": "M5",
    }.get(zone.timeframe.value, zone.timeframe.value)
    kind = {"support": "destek", "resistance": "direnç"}.get(zone.kind, zone.kind)
    return f"{timeframe} {zone.label} / {kind}"


def _positive(value: float) -> bool:
    return isinstance(value, (int, float)) and isfinite(float(value)) and float(value) > 0


def _invalid(
    reference_price: float,
    source: str,
    setup_atr: float,
    minimum_rr: float,
    problem: str,
    stop_distance: float = 0.0,
    stop_atr_multiple: float = 0.0,
    stop_percent: float = 0.0,
    tp_rr_values: Sequence[float] = (),
    notes: Sequence[str] = (),
    target_breakout_watch: TargetBreakoutWatchPlan | None = None,
) -> TradePlanValidation:
    safe_reference = float(reference_price) if _positive(reference_price) else 0.0
    safe_atr = float(setup_atr) if _positive(setup_atr) else 0.0
    return TradePlanValidation(
        False, safe_reference, source, safe_atr,
        max(0.0, stop_distance), max(0.0, stop_atr_multiple),
        max(0.0, stop_percent), max(0.0, minimum_rr),
        tuple(tp_rr_values), (problem,), tuple(notes),
        target_breakout_watch,
    )
