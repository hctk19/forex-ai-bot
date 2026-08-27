"""Post-plan execution-distance safety without manufacturing price levels."""

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from .assets import AssetClass, AssetProfile, get_asset_profile
from .models import TradeIdea, TradePlanValidation


MINIMUM_FX_STOP_PIPS = 8.0
MINIMUM_FX_STOP_ATR = 0.80
MINIMUM_TP1_ATR = 1.00
MINIMUM_INDEX_TP1_ATR = 0.90
MINIMUM_STOP_SPREAD_MULTIPLE = 3.0
EXECUTION_DISTANCE_CODE = "EXECUTION_DISTANCE"


@dataclass(frozen=True)
class ExecutionDistanceAssessment:
    passed: bool
    reason: str
    distance_unit: str
    stop_distance_units: float
    stop_distance_atr: float
    tp1_distance_units: float
    tp1_distance_atr: float
    minimum_rr: float
    actual_rr: float
    spread_multiple: float | None


def assess_execution_distance(
    symbol: str,
    profile: AssetProfile,
    idea: TradeIdea,
    validation: TradePlanValidation,
    *,
    spread: float | None,
) -> ExecutionDistanceAssessment:
    """Validate existing distances; never move SL, TP or entry levels."""
    unit_size, unit = instrument_distance_unit(symbol, profile)
    stop_units = validation.stop_distance / unit_size
    tp1_distance = abs(float(idea.targets[0]) - validation.reference_price)
    tp1_units = tp1_distance / unit_size
    tp1_atr = tp1_distance / validation.setup_atr if validation.setup_atr > 0 else 0.0
    actual_rr = (
        float(validation.tp_rr_values[0])
        if validation.tp_rr_values else (
            tp1_distance / validation.stop_distance if validation.stop_distance > 0 else 0.0
        )
    )
    failures: list[str] = []

    if profile.asset_class == AssetClass.FOREX and (
        stop_units < MINIMUM_FX_STOP_PIPS
        or validation.stop_atr_multiple < MINIMUM_FX_STOP_ATR
    ):
        failures.append(
            f"Yapısal stop yalnızca {stop_units:.1f} pip / "
            f"{validation.stop_atr_multiple:.2f} ATR uzaklıkta; manuel intraday execution "
            f"için gerekli minimum {MINIMUM_FX_STOP_PIPS:.1f} pip / "
            f"{MINIMUM_FX_STOP_ATR:.2f} ATR hareket payını sağlamıyor."
        )

    spread_multiple = None
    if _positive(spread):
        spread_multiple = validation.stop_distance / float(spread)
        if spread_multiple < MINIMUM_STOP_SPREAD_MULTIPLE:
            failures.append(
                f"Yapısal stop güncel gerçek spreadin yalnızca {spread_multiple:.2f} katı; "
                f"gerekli minimum {MINIMUM_STOP_SPREAD_MULTIPLE:.1f} kat sağlanmıyor."
            )

    minimum_tp1_atr = (
        MINIMUM_INDEX_TP1_ATR
        if profile.asset_class == AssetClass.INDEX else MINIMUM_TP1_ATR
    )
    if tp1_atr < minimum_tp1_atr:
        failures.append(
            f"Gerçek karşıt bölgeden gelen TP1 yalnızca {tp1_atr:.2f} ATR uzaklıkta; "
            f"gerekli minimum {minimum_tp1_atr:.2f} ATR mesafe sağlanmıyor."
        )

    return ExecutionDistanceAssessment(
        passed=not failures,
        reason=" ".join(failures),
        distance_unit=unit,
        stop_distance_units=stop_units,
        stop_distance_atr=validation.stop_atr_multiple,
        tp1_distance_units=tp1_units,
        tp1_distance_atr=tp1_atr,
        minimum_rr=validation.minimum_rr,
        actual_rr=actual_rr,
        spread_multiple=spread_multiple,
    )


def instrument_distance_unit(
    symbol: str, profile: AssetProfile | None = None,
) -> tuple[float, str]:
    """Return the single canonical display unit used by gate, logs and Telegram."""
    resolved = profile or get_asset_profile(symbol)
    if resolved.asset_class == AssetClass.FOREX:
        currencies = tuple(part.upper() for part in symbol.split("/"))
        return (0.01 if "JPY" in currencies else 0.0001), "pip"
    return 1.0, "puan"


def _positive(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and isfinite(float(value))
        and float(value) > 0
    )
