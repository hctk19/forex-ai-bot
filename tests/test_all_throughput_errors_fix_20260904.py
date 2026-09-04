from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from pathlib import Path

from market_analyst.cooldown import PersistentCooldown
from market_analyst.models import PriceZone, Timeframe
from market_analyst.trade_plan import _scalp_primary_target_selection


def _zone(tf, strength):
    return PriceZone(
        timeframe=tf, label="Pivot direnç", kind="resistance",
        lower=1.0, upper=1.0, strength=strength, rationale="fixture",
    )


def test_scalp_selector_skips_ordinary_sub_rr_micro_pivots_and_reaches_valid_m15_target():
    # Mirrors the USD/CHF failure pattern from the runtime log: ordinary
    # strength=65 M5 pivots at ~0.93R and ~1.11R must not prevent selection
    # of the next valid M15 target at ~1.35R.
    reference = 100.0
    stop_distance = 1.0
    setup_atr = 1.0
    candidates = (
        (100.93, _zone(Timeframe.M5, 65)),
        (101.11, _zone(Timeframe.M5, 65)),
        (101.35, _zone(Timeframe.M15, 65)),
    )
    selected = _scalp_primary_target_selection(
        candidates=candidates,
        reference_price=reference,
        setup_atr=setup_atr,
        stop_distance=stop_distance,
        minimum_rr=1.15,
        allow_htf_bridge=False,
    )
    assert selected == (2, "LOW_TF")


def test_scalp_selector_still_hard_blocks_genuinely_strong_sub_rr_barrier():
    candidates = (
        (100.90, _zone(Timeframe.M5, 75)),
        (101.35, _zone(Timeframe.M15, 65)),
    )
    selected = _scalp_primary_target_selection(
        candidates=candidates,
        reference_price=100.0,
        setup_atr=1.0,
        stop_distance=1.0,
        minimum_rr=1.15,
        allow_htf_bridge=False,
    )
    assert selected is None


def test_cooldown_blocks_same_direction_but_allows_opposite_direction_full_recheck():
    start = datetime(2026, 9, 4, 12, tzinfo=UTC)
    with TemporaryDirectory(dir=Path.cwd()) as directory:
        path = Path(directory) / "state.db"
        cooldown = PersistentCooldown(path, 60)
        cooldown.mark_sent("EUR/USD", "BUY", now=start)
        assert not cooldown.allows("EUR/USD", "BUY", now=start + timedelta(minutes=10))
        assert cooldown.allows("EUR/USD", "SELL", now=start + timedelta(minutes=10))
        reversal_claim = cooldown.claim(
            "EUR/USD", "SELL", now=start + timedelta(minutes=10)
        )
        assert reversal_claim.allowed
