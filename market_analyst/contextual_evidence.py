"""Catalogue-driven correlation and session evidence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from typing import Sequence

from .assets import AssetProfile
from .news_macro import MacroObservation
from .technical_evidence import EvidenceDirection


@dataclass(frozen=True)
class CorrelationAssessment:
    direction: EvidenceDirection
    score: int
    confirmations: Sequence[str]
    contradictions: Sequence[str]
    bullish_sources: Sequence[str] = ()
    bearish_sources: Sequence[str] = ()
    source_details: Sequence[str] = ()


@dataclass(frozen=True)
class SessionAssessment:
    session: str
    relevant: bool
    liquidity_quality: int
    breakout_reliability: int
    fake_breakout_risk: int
    rationale: Sequence[str]


def assess_correlations(profile: AssetProfile, observations: Sequence[MacroObservation]) -> CorrelationAssessment:
    latest = {
        item.symbol.upper(): item for item in observations
        if isfinite(item.value) and isfinite(item.change_percent)
    }
    bullish = bearish = 0
    confirmations, contradictions = [], []
    bullish_sources, bearish_sources, source_details = [], [], []
    for rule in profile.correlation_rules:
        observation = latest.get(rule.related_symbol.upper())
        if observation is None or observation.change_percent == 0:
            continue
        related_up = observation.change_percent > 0
        supports_up = related_up if rule.relationship == "positive" else not related_up
        if supports_up:
            bullish += rule.weight
            bullish_sources.append(rule.related_symbol)
            confirmations.append(f"{rule.related_symbol} %{observation.change_percent:+.2f} değişimi yükseliş yönünü destekliyor; katalog ilişkisi={rule.relationship}.")
        else:
            bearish += rule.weight
            bearish_sources.append(rule.related_symbol)
            contradictions.append(f"{rule.related_symbol} %{observation.change_percent:+.2f} değişimi düşüş yönünü destekliyor; katalog ilişkisi={rule.relationship}.")
        source_details.append(
            f"{rule.related_symbol}:{rule.relationship}:"
            f"change={observation.change_percent:+.2f}:weight={rule.weight}:"
            f"supports={'BULLISH' if supports_up else 'BEARISH'}"
        )
    if bullish == bearish:
        direction = EvidenceDirection.NEUTRAL
    else:
        direction = EvidenceDirection.BULLISH if bullish > bearish else EvidenceDirection.BEARISH
    score = min(100, 50 + abs(bullish - bearish)) if bullish or bearish else 50
    return CorrelationAssessment(
        direction, score, tuple(confirmations), tuple(contradictions),
        tuple(dict.fromkeys(bullish_sources)), tuple(dict.fromkeys(bearish_sources)),
        tuple(source_details),
    )


def assess_session(profile: AssetProfile, now: datetime) -> SessionAssessment:
    hour = now.hour
    if profile.asset_class.value == "crypto":
        return SessionAssessment("Crypto 24/7", True, 75, 65, 35, ("Kripto piyasası kesintisiz işlem görür; hafta sonu ve borsaya özgü likidite koşullarında yine de dikkatli olunmalı.",))
    if 12 <= hour < 16:
        session = "London/New York kesişimi"
        aliases = {"London", "New York"}
        liquidity, reliability, fake_risk = 90, 85, 25
    elif 7 <= hour < 16:
        session = "London"
        aliases = {"London"}
        liquidity, reliability, fake_risk = 80, 75, 35
    elif 12 <= hour < 21:
        session = "New York"
        aliases = {"New York"}
        liquidity, reliability, fake_risk = 82, 78, 32
    elif 0 <= hour < 8:
        session = "Asia"
        aliases = {"Tokyo", "Sydney"}
        liquidity, reliability, fake_risk = 65, 60, 45
    else:
        session = "Seans dışı"
        aliases = set()
        liquidity, reliability, fake_risk = 40, 40, 65
    relevant = bool(aliases.intersection(profile.active_sessions))
    if not relevant:
        liquidity = max(25, liquidity - 20)
        reliability = max(25, reliability - 20)
        fake_risk = min(90, fake_risk + 15)
    rationale = (
        f"{session}, {profile.symbol} için {'uygun' if relevant else 'düşük yoğunluklu'} seanstır.",
        f"Likidite kalitesi={liquidity}, kırılım güvenilirliği={reliability}, sahte kırılım riski={fake_risk}.",
    )
    return SessionAssessment(session, relevant, liquidity, reliability, fake_risk, rationale)
