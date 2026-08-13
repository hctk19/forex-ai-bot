"""Structure-first intraday trade planning with deterministic sanity gates."""

from __future__ import annotations

import os
from math import isfinite
from typing import Sequence

from .models import PriceZone, TradeIdea, TradePlanValidation, TradeTarget
from .multi_timeframe import TrendDirection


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
) -> tuple[TradeIdea | None, TradePlanValidation]:
    """Build levels from actual zones, then use ATR/RR only as validation."""
    if not _positive(reference_price) or not _positive(setup_atr):
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr,
            "Kurulum ATR veya referans fiyatı geçerli değil.",
        )

    stop_zone = _nearest_stop_zone(direction, reference_price, entry_zones)
    if stop_zone is None:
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
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr,
            "Yapısal stop girişin doğru tarafında sonlu ve pozitif bir fiyat üretmiyor.",
        )

    stop_distance = abs(reference_price - stop)
    stop_atr_multiple = stop_distance / setup_atr
    stop_percent = stop_distance / reference_price * 100
    minimum_stop = max(0.0, float(os.getenv("MIN_STOP_ATR_MULTIPLE", "0.50")))
    maximum_stop = max(minimum_stop, float(os.getenv("MAX_STOP_ATR_MULTIPLE", "2.50")))
    if stop_atr_multiple > maximum_stop:
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr, FAR_STOP_REASON,
            stop_distance, stop_atr_multiple, stop_percent,
        )
    if stop_atr_multiple < minimum_stop:
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr, TIGHT_STOP_REASON,
            stop_distance, stop_atr_multiple, stop_percent,
        )

    candidates = _target_candidates(direction, reference_price, target_zones, setup_atr)
    if not candidates:
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr, NO_TARGET_REASON,
            stop_distance, stop_atr_multiple, stop_percent,
        )

    first_price, first_zone = candidates[0]
    first_rr = abs(first_price - reference_price) / stop_distance
    if first_rr < minimum_rr:
        return None, _invalid(
            reference_price, reference_price_source, setup_atr, minimum_rr, LOW_RR_REASON,
            stop_distance, stop_atr_multiple, stop_percent, (first_rr,),
            (f"En yakın karşıt bölge: {_zone_source(first_zone)}",),
        )

    target_details = tuple(
        TradeTarget(
            target_price=price,
            rr=abs(price - reference_price) / stop_distance,
            distance=abs(price - reference_price),
            atr_multiple=abs(price - reference_price) / setup_atr,
            source_zone=_zone_source(zone),
            rationale=f"TP{index}: {_zone_source(zone)}",
        )
        for index, (price, zone) in enumerate(candidates[:3], 1)
    )
    targets = tuple(item.target_price for item in target_details)
    validation = TradePlanValidation(
        True, reference_price, reference_price_source, setup_atr,
        stop_distance, stop_atr_multiple, stop_percent, minimum_rr,
        tuple(item.rr for item in target_details), (),
        (
            f"Stop kaynağı: {_zone_source(stop_zone)}",
            *(f"Hedef kaynağı: {item.source_zone}" for item in target_details),
        ),
    )
    entry_half_width = setup_atr * 0.05
    idea = TradeIdea(
        reference_price - entry_half_width,
        reference_price + entry_half_width,
        stop,
        targets,
        "Stop, M15/M5 yapısal geçersizlik seviyesi ve ATR tamponıyla belirlenmiştir; seviyeler broker üzerinde doğrulanmalıdır.",
        tuple(item.rationale for item in target_details),
        reference_price,
        reference_price_source,
        setup_atr,
        target_details,
    )
    return idea, validation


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
            ((zone.lower, zone) for zone in zones if zone.kind == "resistance" and zone.lower > reference_price),
            key=lambda item: item[0],
        )
    else:
        raw = sorted(
            ((zone.upper, zone) for zone in zones if zone.kind == "support" and zone.upper < reference_price),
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
) -> TradePlanValidation:
    safe_reference = float(reference_price) if _positive(reference_price) else 0.0
    safe_atr = float(setup_atr) if _positive(setup_atr) else 0.0
    return TradePlanValidation(
        False, safe_reference, source, safe_atr,
        max(0.0, stop_distance), max(0.0, stop_atr_multiple),
        max(0.0, stop_percent), max(0.0, minimum_rr),
        tuple(tp_rr_values), (problem,), tuple(notes),
    )
