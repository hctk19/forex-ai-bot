from market_analyst.decision import TrendPath, assess_trend_path_directions
from market_analyst.models import Timeframe
from market_analyst.multi_timeframe import TrendDirection

B = TrendDirection.BULLISH
S = TrendDirection.BEARISH
N = TrendDirection.NEUTRAL


def _dirs(**overrides):
    d = {
        Timeframe.WEEKLY: S,
        Timeframe.DAILY: N,
        Timeframe.H4: B,
        Timeframe.H1: B,
        Timeframe.M15: B,
        Timeframe.M5: N,
    }
    d.update(overrides)
    return d


def test_h1_m15_aligned_m5_neutral_reaches_pullback_path(monkeypatch):
    monkeypatch.setenv("SCALP_NEUTRAL_TF_BRIDGE_ENABLED", "true")
    result = assess_trend_path_directions(_dirs(), B)
    assert result.path in {TrendPath.STRICT, TrendPath.PULLBACK_CONTINUATION}
    # Existing strict/H1+M15 lane remains valid; the patch must never downgrade it.
    assert result.reason in {"EXISTING_STRICT_ALIGNMENT", "SCALP_H1_M15_PRIMARY_HIERARCHY", "SCALP_NEUTRAL_TF_BRIDGE"}


def test_m15_aligned_m5_neutral_h1_neutral_h4_aligned_is_bridge(monkeypatch):
    monkeypatch.setenv("SCALP_NEUTRAL_TF_BRIDGE_ENABLED", "true")
    result = assess_trend_path_directions(
        _dirs(**{Timeframe.H1: N, Timeframe.H4: B, Timeframe.M15: B, Timeframe.M5: N}), B
    )
    assert result.path == TrendPath.PULLBACK_CONTINUATION
    assert result.reason == "SCALP_NEUTRAL_TF_BRIDGE"


def test_h1_m5_aligned_m15_neutral_is_bridge(monkeypatch):
    monkeypatch.setenv("SCALP_NEUTRAL_TF_BRIDGE_ENABLED", "true")
    result = assess_trend_path_directions(
        _dirs(**{Timeframe.H1: B, Timeframe.H4: N, Timeframe.M15: N, Timeframe.M5: B}), B
    )
    assert result.path == TrendPath.PULLBACK_CONTINUATION
    assert result.reason == "SCALP_NEUTRAL_TF_BRIDGE"


def test_opposite_m5_is_never_bridged(monkeypatch):
    monkeypatch.setenv("SCALP_NEUTRAL_TF_BRIDGE_ENABLED", "true")
    result = assess_trend_path_directions(
        _dirs(**{Timeframe.M15: B, Timeframe.M5: S, Timeframe.H1: B, Timeframe.H4: B}), B
    )
    assert result.reason != "SCALP_NEUTRAL_TF_BRIDGE"


def test_opposite_m15_is_never_bridged(monkeypatch):
    monkeypatch.setenv("SCALP_NEUTRAL_TF_BRIDGE_ENABLED", "true")
    result = assess_trend_path_directions(
        _dirs(**{Timeframe.M15: S, Timeframe.M5: B, Timeframe.H1: B, Timeframe.H4: B}), B
    )
    assert result.reason != "SCALP_NEUTRAL_TF_BRIDGE"


def test_bridge_respects_opposing_weight_cap(monkeypatch):
    monkeypatch.setenv("SCALP_NEUTRAL_TF_BRIDGE_ENABLED", "true")
    monkeypatch.setenv("SCALP_NEUTRAL_TF_BRIDGE_MAX_OPPOSING_WEIGHT", "20")
    result = assess_trend_path_directions(
        _dirs(**{Timeframe.WEEKLY: S, Timeframe.DAILY: S, Timeframe.H4: B,
                 Timeframe.H1: N, Timeframe.M15: B, Timeframe.M5: N}), B
    )
    assert result.reason != "SCALP_NEUTRAL_TF_BRIDGE"
