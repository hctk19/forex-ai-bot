from __future__ import annotations

import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from market_analyst.assets import get_asset_profile
from market_analyst.decision import (
    ConfirmationAssessment, ConfirmationTier, TrendPath, TrendPathAssessment,
    _direction, _price_action_rejection_ai_path,
)
from market_analyst.ig_provider import IGMarketDataProvider
from market_analyst.market_structure import StructureBias
from market_analyst.models import MarketRegime, Timeframe
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.technical_evidence import EvidenceDirection


def _assessment(direction):
    return SimpleNamespace(direction=direction)


def test_index_m5_m15_direction_survives_missing_h1_context_but_fx_path_is_unchanged():
    trend = SimpleNamespace(
        direction=TrendDirection.NEUTRAL,
        assessments={
            Timeframe.M5: _assessment(TrendDirection.BULLISH),
            Timeframe.M15: _assessment(TrendDirection.BULLISH),
            Timeframe.H1: _assessment(TrendDirection.INSUFFICIENT_DATA),
        },
    )
    structure = SimpleNamespace(bias=StructureBias.BULLISH)
    assert _direction(trend, structure, profile=get_asset_profile("NAS100")) == TrendDirection.BULLISH
    assert _direction(trend, structure, profile=get_asset_profile("EUR/NZD")) is None


def test_wti_strong_trend_price_action_contradiction_routes_to_ai_not_hard_block():
    price_action = SimpleNamespace(
        signals=(
            SimpleNamespace(direction=EvidenceDirection.BEARISH, strength=70, kind="false_breakout"),
            SimpleNamespace(direction=EvidenceDirection.BEARISH, strength=65, kind="rejection_wick"),
        ),
        bullish_score=21,
        bearish_score=50,
    )
    trend_path = TrendPathAssessment(TrendPath.STRICT, 100, 100, 0, "EXISTING_STRICT_ALIGNMENT")
    confirmation = ConfirmationAssessment(
        ConfirmationTier.NORMAL_CONFIRMATION, 6, 1, ("TREND",), True, "NORMAL_CONFLUENCE"
    )
    regime = SimpleNamespace(regime=MarketRegime.STRONG_TREND)
    technical = SimpleNamespace(
        serious_contradiction=False,
        adx=45.0,
        dominant_direction=EvidenceDirection.BULLISH,
        quality_score=70.0,
    )
    eligible, reason = _price_action_rejection_ai_path(
        direction=TrendDirection.BULLISH,
        price_action=price_action,
        trend_path=trend_path,
        confirmation=confirmation,
        regime=regime,
        technical=technical,
        adx=SimpleNamespace(confirmation=True, serious_contradiction=False),
        candidate_confidence=75,
        profile=get_asset_profile("WTI"),
    )
    assert eligible is True
    assert reason == "SCALP_FAMILY_STRONG_TREND_PRICE_ACTION_AI_REVIEW"


def test_ig_403_opens_auth_circuit_and_second_attempt_does_not_hit_transport():
    calls = []

    def transport(request, timeout=None):
        calls.append(request)
        raise HTTPError(request.full_url, 403, "Forbidden", {}, io.BytesIO(b"{}"))

    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        "IG_API_KEY": "key", "IG_IDENTIFIER": "user", "IG_PASSWORD": "pass",
        "IG_ENVIRONMENT": "DEMO", "IG_AUTH_FAILURE_COOLDOWN_SEC": "300",
        "V2_STATE_DIR": directory,
    }, clear=False):
        provider = IGMarketDataProvider(
            cache_path=Path(directory) / "ig.db", transport=transport,
        )
        assert provider.authenticate() is False
        assert provider.authenticate(force=True) is False
        assert len(calls) == 1
        assert provider.auth_failure_reason == "AUTH_COOLDOWN"
