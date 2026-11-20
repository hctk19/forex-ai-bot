"""Regressions from actual Render metal exceptions and weekly-pause logs."""
from datetime import UTC,datetime
from types import SimpleNamespace as NS
import pytest
from market_analyst.assets import PROFILES
from market_analyst.decision import _price_action_rejection_ai_path,RegimeAdxAssessment
from market_analyst.family_strategies import weekly_pause
from market_analyst.models import MarketRegime
from market_analyst.multi_timeframe import TrendDirection
from market_analyst.technical_evidence import TechnicalAssessment,AdxState,EvidenceDirection
from market_analyst.decision import TrendPath

@pytest.mark.parametrize('symbol',['XAU/USD','XAG/USD','BRENT','NAS100'])
@pytest.mark.parametrize('side',[TrendDirection.BULLISH,TrendDirection.BEARISH])
@pytest.mark.parametrize('assessment',['clear','contradiction','missing'])
def test_real_technical_model_does_not_crash_family_rejection_review(monkeypatch,symbol,side,assessment):
    monkeypatch.setenv('CONTROLLED_PRICE_ACTION_REJECTION_AI_PATH_ENABLED','true')
    monkeypatch.setenv('SCALP_FAMILY_STRONG_TREND_PA_AI_BRIDGE','true')
    bullish=side==TrendDirection.BULLISH
    technical=TechnicalAssessment((),80 if bullish else 10,10 if bullish else 80,
        80,1,1,35,34,1,AdxState.STRONG_RISING,())
    opposite=EvidenceDirection.BEARISH if bullish else EvidenceDirection.BULLISH
    pa=NS(signals=(NS(direction=opposite,strength=65,kind='rejection_wick'),),
          bullish_score=30,bearish_score=30)
    adx=(None if assessment=='missing' else
         RegimeAdxAssessment(10,assessment=='clear',assessment=='contradiction','test'))
    result,reason=_price_action_rejection_ai_path(
        direction=side,price_action=pa,
        trend_path=NS(path=TrendPath.STRICT,alignment_score=100,dominant_weight=100,opposing_weight=0),
        confirmation=NS(confirmations=7,contradictions=0),
        regime=NS(regime=MarketRegime.STRONG_TREND),technical=technical,adx=adx,
        candidate_confidence=80,profile=PROFILES[symbol])
    assert result is (assessment=='clear')
    if assessment!='clear':
        assert reason=='ADX_CONFIRMATION_REQUIRED'
    # This legacy helper only marks review eligibility, never final approval.

@pytest.mark.parametrize('stamp,paused',[
    ('2026-11-20T21:47:00+00:00',False),
    ('2026-11-20T22:00:00+00:00',True),
    ('2026-07-10T20:59:00+00:00',False),
    ('2026-07-10T21:00:00+00:00',True),
    ('2026-11-22T21:59:00+00:00',True),
    ('2026-11-22T22:00:00+00:00',False),
    ('2026-07-12T20:59:00+00:00',True),
    ('2026-07-12T21:00:00+00:00',False),
    ('2026-11-21T12:00:00+00:00',True),
])
def test_weekly_pause_uses_new_york_clock_and_dst(stamp,paused):
    assert weekly_pause(datetime.fromisoformat(stamp)) is paused
