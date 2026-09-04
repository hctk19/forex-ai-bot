"""Post-plan execution-distance safety without manufacturing price levels."""

from __future__ import annotations

from dataclasses import dataclass
from math import isclose, isfinite
import os

from .assets import AssetClass, AssetProfile, get_asset_profile
from .models import TradeIdea, TradePlanValidation


MINIMUM_FX_STOP_PIPS = 8.0
ADAPTIVE_FX_STOP_MIN_PIPS = 2.5
ADAPTIVE_FX_STOP_ATR_MULTIPLE = 1.50
ADAPTIVE_FX_STOP_MAX_ATR_MULTIPLE = 2.25
# Keep the post-plan execution gate aligned with the final strict-safety gate.
# A lower planning floor can create a valid A/A+ plan that is guaranteed to be
# rejected a few milliseconds later as STOP_TOO_TIGHT.
MINIMUM_FX_STOP_ATR = 1.00
MINIMUM_TP1_ATR = 1.00
MINIMUM_INDEX_TP1_ATR = 0.90
MINIMUM_STOP_SPREAD_MULTIPLE = 3.0
EXECUTION_DISTANCE_CODE = "EXECUTION_DISTANCE"


def minimum_fx_stop_atr() -> float:
    """Return the effective FX stop floor shared by planning and safety.

    The strict-safety environment setting may raise the floor, but it cannot
    lower the manual-execution baseline defined in this module.
    """
    raw = os.getenv("STRICT_MIN_STOP_ATR_FOREX", str(MINIMUM_FX_STOP_ATR))
    try:
        configured = float(raw)
    except (TypeError, ValueError):
        configured = MINIMUM_FX_STOP_ATR
    if not isfinite(configured) or configured <= 0:
        configured = MINIMUM_FX_STOP_ATR
    return max(MINIMUM_FX_STOP_ATR, configured)



def minimum_fx_stop_pips_for_atr(symbol: str, setup_atr: float) -> float:
    """Return a volatility-adaptive FX pip floor for scalp execution.

    The legacy fixed 8-pip floor can become 3-5 ATR in quiet majors and turn a
    valid structural stop into an automatic STOP_VALIDATION failure.  Keep the
    8-pip value as a ceiling in normal volatility, but scale down with M5 ATR.
    The ATR floor remains independently enforced, so this never permits a stop
    inside the configured structural ATR minimum.
    """
    unit_size, _ = instrument_distance_unit(symbol)
    if not _positive(setup_atr) or not _positive(unit_size):
        return MINIMUM_FX_STOP_PIPS
    atr_pips = float(setup_atr) / float(unit_size)
    try:
        minimum_pips = max(0.0, float(os.getenv(
            "SCALP_FX_STOP_MIN_PIPS", str(ADAPTIVE_FX_STOP_MIN_PIPS),
        )))
        target_atr = max(1.0, float(os.getenv(
            "SCALP_FX_STOP_TARGET_ATR", str(ADAPTIVE_FX_STOP_ATR_MULTIPLE),
        )))
        maximum_atr = max(target_atr, float(os.getenv(
            "SCALP_FX_STOP_MAX_FLOOR_ATR", str(ADAPTIVE_FX_STOP_MAX_ATR_MULTIPLE),
        )))
    except (TypeError, ValueError):
        minimum_pips = ADAPTIVE_FX_STOP_MIN_PIPS
        target_atr = ADAPTIVE_FX_STOP_ATR_MULTIPLE
        maximum_atr = ADAPTIVE_FX_STOP_MAX_ATR_MULTIPLE
    desired = max(atr_pips, min(MINIMUM_FX_STOP_PIPS, max(minimum_pips, target_atr * atr_pips)))
    return max(atr_pips, min(desired, maximum_atr * atr_pips))


def minimum_stop_atr(asset_class: AssetClass) -> float:
    """Return the strict stop floor shared by planning and final safety."""
    defaults = {
        AssetClass.FOREX: MINIMUM_FX_STOP_ATR,
        AssetClass.INDEX: 1.00,
        AssetClass.METAL: 1.10,
        AssetClass.ENERGY: 1.10,
        AssetClass.CRYPTO: 1.20,
    }
    if asset_class == AssetClass.FOREX:
        return minimum_fx_stop_atr()
    default = defaults[asset_class]
    raw = os.getenv(f"STRICT_MIN_STOP_ATR_{asset_class.value.upper()}", str(default))
    try:
        configured = float(raw)
    except (TypeError, ValueError):
        configured = default
    if not isfinite(configured) or configured <= 0:
        configured = default
    return configured


def stop_atr_below_floor(actual: float, minimum: float) -> bool:
    """Compare ATR floors without rejecting an exactly normalized float."""
    return actual < minimum and not isclose(
        actual, minimum, rel_tol=1e-9, abs_tol=1e-12,
    )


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

    minimum_stop_atr = minimum_fx_stop_atr()
    adaptive_minimum_pips = minimum_fx_stop_pips_for_atr(symbol, validation.setup_atr)
    pips_below_floor = stop_units < adaptive_minimum_pips and not isclose(
        stop_units, adaptive_minimum_pips, rel_tol=1e-9, abs_tol=1e-9,
    )
    if profile.asset_class == AssetClass.FOREX and (
        pips_below_floor
        or stop_atr_below_floor(validation.stop_atr_multiple, minimum_stop_atr)
    ):
        failures.append(
            f"Yapısal stop yalnızca {stop_units:.1f} pip / "
            f"{validation.stop_atr_multiple:.2f} ATR uzaklıkta; scalp execution "
            f"için volatiliteye göre gerekli minimum {adaptive_minimum_pips:.1f} pip / "
            f"{minimum_stop_atr:.2f} ATR hareket payını sağlamıyor."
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
