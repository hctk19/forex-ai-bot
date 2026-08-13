"""Auditable News & Macro Intelligence for the V2 market analyst.

This module is analysis-only.  It collects source-attributed headlines,
normalizes economic-calendar events, groups duplicate coverage into events,
and produces evidence for a later decision engine.  It never creates an order
and never invents news when a source or semantic interpretation is unavailable.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import Enum
from typing import Iterable, Mapping, Protocol, Sequence
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET


class Direction(str, Enum):
    BULLISH = "bullish"
    BEARISH = "bearish"
    NEUTRAL = "neutral"
    UNKNOWN = "unknown"


class Freshness(str, Enum):
    FRESH = "fresh"
    AGING = "aging"
    STALE = "stale"
    EXPIRED = "expired"


@dataclass(frozen=True)
class SourceArticle:
    headline: str
    source: str
    url: str
    published_at: datetime
    summary: str = ""

    def __post_init__(self) -> None:
        if not self.headline.strip() or not self.source.strip() or not self.url.strip():
            raise ValueError("A source article requires headline, source, and URL.")
        if self.published_at.tzinfo is None:
            raise ValueError("A source article timestamp must include a timezone.")


@dataclass(frozen=True)
class AssetImpact:
    asset: str
    direction: Direction
    strength: int
    rationale: str

    def __post_init__(self) -> None:
        if not 0 <= self.strength <= 100:
            raise ValueError("Impact strength must be in the range 0..100.")


@dataclass(frozen=True)
class SemanticAssessment:
    article: SourceArticle
    event_type: str
    summary: str
    impacts: Sequence[AssetImpact]
    confidence: int

    def __post_init__(self) -> None:
        if not 0 <= self.confidence <= 100:
            raise ValueError("Semantic confidence must be in the range 0..100.")


@dataclass(frozen=True)
class NewsEvent:
    event_id: str
    event_type: str
    summary: str
    articles: Sequence[SourceArticle]
    impacts: Sequence[AssetImpact]
    latest_at: datetime
    freshness: Freshness
    confidence: int


@dataclass(frozen=True)
class EconomicEvent:
    title: str
    scheduled_at: datetime
    impact: str
    affected_assets: Sequence[str]
    source: str
    source_url: str
    actual: str | None = None
    forecast: str | None = None
    previous: str | None = None

    @property
    def is_high_impact(self) -> bool:
        return self.impact.lower() == "high"


@dataclass(frozen=True)
class MacroObservation:
    symbol: str
    value: float
    change_percent: float
    observed_at: datetime
    source: str

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None:
            raise ValueError("Macro observation timestamp must include a timezone.")


@dataclass(frozen=True)
class MacroEvidence:
    factor: str
    direction: Direction
    strength: int
    rationale: str
    observed_at: datetime
    source: str


@dataclass(frozen=True)
class IntradayMarketState:
    """Current price context supplied by the technical layer, not inferred from news."""

    symbol: str
    change_percent: float
    direction: Direction
    near_resistance: bool
    near_support: bool
    observed_at: datetime
    source: str

    def __post_init__(self) -> None:
        if self.observed_at.tzinfo is None:
            raise ValueError("Intraday market-state timestamp must include a timezone.")


@dataclass(frozen=True)
class NewsMacroContext:
    symbol: str
    available: bool
    event_impacts: Sequence[AssetImpact]
    macro_evidence: Sequence[MacroEvidence]
    related_calendar_events: Sequence[EconomicEvent]
    events: Sequence[NewsEvent]
    market_state: IntradayMarketState | None
    narrative: str
    data_quality_notes: Sequence[str]


class NewsSource(Protocol):
    def fetch(self) -> Sequence[SourceArticle]:
        """Return source-attributed articles with timestamps, or raise a source error."""


class SemanticInterpreter(Protocol):
    def assess(self, article: SourceArticle, assets: Sequence[str]) -> SemanticAssessment | None:
        """Return structured semantic evidence; None means no trustworthy interpretation."""


class RssNewsSource:
    """Direct RSS source adapter; use publisher/official feeds rather than scraped pages."""

    def __init__(self, source_name: str, feed_url: str, timeout_seconds: int = 15) -> None:
        self.source_name = source_name
        self.feed_url = feed_url
        self.timeout_seconds = timeout_seconds

    def fetch(self) -> Sequence[SourceArticle]:
        request = Request(self.feed_url, headers={"User-Agent": "ForexAIAnalyst/2.0"})
        with urlopen(request, timeout=self.timeout_seconds) as response:
            payload = response.read()
        root = ET.fromstring(payload)
        articles: list[SourceArticle] = []
        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            url = (item.findtext("link") or "").strip()
            published = _parse_rss_timestamp(item.findtext("pubDate") or item.findtext("published") or "")
            if title and url and published:
                articles.append(SourceArticle(title, self.source_name, url, published, (item.findtext("description") or "").strip()))
        return tuple(articles)


class FinancialModelingPrepCalendarSource:
    """FMP economic calendar adapter returning source-attributed V2 events."""

    BASE_URL = "https://financialmodelingprep.com/stable/economic-calendar"

    def __init__(self, api_key: str | None = None, timeout_seconds: int = 15) -> None:
        self.api_key = api_key or os.getenv("FMP_API_KEY", "").strip()
        self.timeout_seconds = timeout_seconds

    def fetch(self, start: datetime, end: datetime) -> Sequence[EconomicEvent]:
        if not self.api_key:
            return ()
        query = urlencode({"from": start.date().isoformat(), "to": end.date().isoformat(), "apikey": self.api_key})
        request = Request(f"{self.BASE_URL}?{query}", headers={"User-Agent": "ForexAIAnalyst/2.0"})
        try:
            with urlopen(request, timeout=self.timeout_seconds) as response:
                payload = json.loads(response.read())
        except Exception:
            return ()
        if not isinstance(payload, list):
            return ()
        events: list[EconomicEvent] = []
        for item in payload:
            if not isinstance(item, Mapping):
                continue
            scheduled_at = _parse_provider_timestamp(item.get("date") or item.get("datetime"))
            if scheduled_at is None:
                continue
            currency = str(item.get("currency") or "").upper()
            country = str(item.get("country") or item.get("countryLabel") or "").upper()
            affected = tuple(token for token in (currency, country) if token)
            events.append(EconomicEvent(
                title=str(item.get("event") or item.get("name") or "Economic event"),
                scheduled_at=scheduled_at,
                impact=str(item.get("impact") or item.get("importance") or "unknown"),
                affected_assets=affected,
                source="Financial Modeling Prep economic calendar",
                source_url=self.BASE_URL,
                actual=_string_or_none(item.get("actual")),
                forecast=_string_or_none(item.get("estimate") or item.get("forecast")),
                previous=_string_or_none(item.get("previous")),
            ))
        return tuple(events)


class OpenAISemanticInterpreter:
    """Optional structured interpreter.  It is never a data source or risk override."""

    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "").strip()
        self.model = model or os.getenv("OPENAI_NEWS_MODEL", "gpt-5")

    def assess(self, article: SourceArticle, assets: Sequence[str]) -> SemanticAssessment | None:
        if not self.api_key:
            return None
        from openai import OpenAI

        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["event_type", "summary", "confidence", "impacts"],
            "properties": {
                "event_type": {"type": "string"},
                "summary": {"type": "string"},
                "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
                "impacts": {
                    "type": "array",
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "required": ["asset", "direction", "strength", "rationale"],
                        "properties": {
                            "asset": {"type": "string", "enum": list(assets)},
                            "direction": {"type": "string", "enum": [item.value for item in Direction]},
                            "strength": {"type": "integer", "minimum": 0, "maximum": 100},
                            "rationale": {"type": "string"},
                        },
                    },
                },
            },
        }
        prompt = build_semantic_prompt(article, assets)
        try:
            client = OpenAI(api_key=self.api_key)
            response = client.responses.create(
                model=self.model,
                input=prompt,
                store=False,
                text={"format": {"type": "json_schema", "name": "news_assessment", "strict": True, "schema": schema}},
            )
            payload = json.loads(response.output_text)
            impacts = tuple(AssetImpact(item["asset"], Direction(item["direction"]), item["strength"], item["rationale"]) for item in payload["impacts"])
            return SemanticAssessment(article, payload["event_type"], payload["summary"], impacts, payload["confidence"])
        except Exception:
            return None


def build_semantic_prompt(article: SourceArticle, assets: Sequence[str]) -> str:
    return (
        "Interpret only the supplied news article. Do not invent facts, prices, or events. "
        "Return UNKNOWN/NEUTRAL if the impact cannot be justified. The output is evidence for "
        "a human market analyst, never an instruction to trade. "
        "Respond in Turkish. Use concise, professional trading language. "
        "Do not translate instrument symbols, indicator names, timeframe names, "
        "or standard market abbreviations unnecessarily.\n\n"
        f"Source: {article.source}\nPublished: {article.published_at.isoformat()}\n"
        f"Headline: {article.headline}\nSummary: {article.summary}\nAssets: {', '.join(assets)}"
    )


class NewsMacroIntelligence:
    """Builds auditable context; unavailable input stays unavailable rather than inferred."""

    def build(
        self,
        symbol: str,
        articles: Sequence[SourceArticle],
        calendar: Sequence[EconomicEvent],
        observations: Sequence[MacroObservation],
        interpreter: SemanticInterpreter | None,
        *,
        now: datetime | None = None,
        market_state: IntradayMarketState | None = None,
        assessments: Sequence[SemanticAssessment] | None = None,
    ) -> NewsMacroContext:
        now = now or datetime.now(UTC)
        assets = _relevant_assets(symbol)
        if assessments is None:
            selected = tuple(filter(None, (interpreter.assess(article, assets) for article in articles))) if interpreter else ()
        else:
            relevant = set(assets)
            selected = tuple(
                assessment for assessment in assessments
                if any(impact.asset in relevant for impact in assessment.impacts)
            )
        events = group_news_events(selected, now)
        related_calendar = tuple(event for event in calendar if _matches_symbol(event.affected_assets, symbol))
        impacts = tuple(impact for event in events for impact in event.impacts if impact.asset == symbol)
        macro = build_macro_evidence(symbol, observations, now)
        notes: list[str] = []
        if not articles:
            notes.append("Haber kaynağı bulunmadı / güncel haber değerlendirmesi sınırlı.")
        elif assessments is None and not interpreter:
            notes.append("Semantik yorumlayıcı yapılandırılmadı; kaynak makaleler yön çıkarımı yapılmadan korundu.")
        elif not selected:
            notes.append("Hiçbir haber için güvenilir semantik yorum üretilemedi.")
        if not observations:
            notes.append("Zaman damgalı makro gözlem sağlanmadı.")
        if market_state is None:
            notes.append("Gün içi fiyat durumu sağlanmadı; haberler mevcut hareket veya yakın bölgelerle karşılaştırılamıyor.")
        narrative = build_intraday_narrative(symbol, impacts, macro, related_calendar, market_state)
        return NewsMacroContext(symbol, bool(events or macro or related_calendar), impacts, macro, related_calendar, events, market_state, narrative, tuple(notes))


def group_news_events(assessments: Sequence[SemanticAssessment], now: datetime) -> tuple[NewsEvent, ...]:
    """Merge same-event coverage while preserving every source article and timestamp."""
    groups: list[list[SemanticAssessment]] = []
    for assessment in sorted(assessments, key=lambda item: item.article.published_at):
        match = next((group for group in groups if _same_event(assessment, group[0])), None)
        (match if match is not None else groups.append([]) or groups[-1]).append(assessment)
    events: list[NewsEvent] = []
    for group in groups:
        latest = max(item.article.published_at for item in group)
        impacts = _merge_impacts(group)
        events.append(NewsEvent(_event_id(group), group[0].event_type, group[0].summary, tuple(item.article for item in group), impacts, latest, freshness_at(latest, now), round(sum(item.confidence for item in group) / len(group))))
    return tuple(events)


def freshness_at(published_at: datetime, now: datetime) -> Freshness:
    age = max(0.0, (now - published_at).total_seconds() / 3600)
    if age <= 6:
        return Freshness.FRESH
    if age <= 24:
        return Freshness.AGING
    if age <= 72:
        return Freshness.STALE
    return Freshness.EXPIRED


def build_macro_evidence(symbol: str, observations: Sequence[MacroObservation], now: datetime) -> tuple[MacroEvidence, ...]:
    """Derive only well-defined cross-asset context from timestamped observations."""
    latest = {item.symbol.upper(): item for item in observations if _fresh_observation(item, now)}
    evidence: list[MacroEvidence] = []
    def add(observation_symbol: str, direction: Direction, strength: int, rationale: str) -> None:
        item = latest.get(observation_symbol)
        if item:
            evidence.append(MacroEvidence(observation_symbol, direction, strength, rationale, item.observed_at, item.source))
    if symbol == "XAU/USD":
        if latest.get("DXY") and latest["DXY"].change_percent < 0: add("DXY", Direction.BULLISH, _strength(latest["DXY"]), "Zayıflayan DXY altını destekliyor.")
        if latest.get("US10Y") and latest["US10Y"].change_percent < 0: add("US10Y", Direction.BULLISH, _strength(latest["US10Y"]), "Gerileyen ABD tahvil faizleri altını destekliyor.")
        if latest.get("VIX") and latest["VIX"].change_percent > 0: add("VIX", Direction.BULLISH, _strength(latest["VIX"]), "Yükselen volatilite altına yönelik güvenli liman talebini destekleyebilir.")
    elif symbol == "USD/JPY":
        if latest.get("DXY") and latest["DXY"].change_percent > 0: add("DXY", Direction.BULLISH, _strength(latest["DXY"]), "Güçlenen DXY, USD tarafındaki talebi destekliyor.")
        if latest.get("US10Y") and latest["US10Y"].change_percent > 0: add("US10Y", Direction.BULLISH, _strength(latest["US10Y"]), "Yükselen ABD tahvil faizleri getiri farkı tezini destekliyor.")
        if latest.get("VIX") and latest["VIX"].change_percent > 0: add("VIX", Direction.BEARISH, _strength(latest["VIX"]), "Riskten kaçış koşulları JPY talebini destekleyebilir.")
    elif symbol in {"WTI", "BRENT"}:
        other = "BRENT" if symbol == "WTI" else "WTI"
        if latest.get(other) and latest[other].change_percent > 0: add(other, Direction.BULLISH, _strength(latest[other]), f"{other} gücü ilgili petrol göstergesini destekliyor.")
        if latest.get("DXY") and latest["DXY"].change_percent > 0: add("DXY", Direction.BEARISH, _strength(latest["DXY"]), "Güçlenen dolar, dolar cinsi ham petrol üzerinde baskı oluşturabilir.")
    else:
        dxy = latest.get("DXY")
        yield10 = latest.get("US10Y")
        vix = latest.get("VIX")
        if "/" in symbol and "USD" in symbol:
            usd_is_base = symbol.startswith("USD/")
            if dxy and dxy.change_percent:
                direction = Direction.BULLISH if (dxy.change_percent > 0) == usd_is_base else Direction.BEARISH
                add("DXY", direction, _strength(dxy), "DXY yönü paritenin USD tarafına göre eşleştirildi.")
            if yield10 and yield10.change_percent:
                direction = Direction.BULLISH if (yield10.change_percent > 0) == usd_is_base else Direction.BEARISH
                add("US10Y", direction, _strength(yield10), "ABD tahvil faizi yönü paritenin USD tarafına göre eşleştirildi.")
        if symbol in {"US30", "NAS100", "SPX500", "GER40", "UK100", "JPN225"} and vix and vix.change_percent:
            add("VIX", Direction.BEARISH if vix.change_percent > 0 else Direction.BULLISH, _strength(vix), "VIX yönü hisse endeksleri için varlıklar arası risk iştahı kanıtı sağlıyor.")
    return tuple(evidence)


def build_intraday_narrative(symbol: str, impacts: Sequence[AssetImpact], macro: Sequence[MacroEvidence], calendar: Sequence[EconomicEvent], market_state: IntradayMarketState | None = None) -> str:
    bullish = sum(item.strength for item in (*impacts, *macro) if item.direction == Direction.BULLISH)
    bearish = sum(item.strength for item in (*impacts, *macro) if item.direction == Direction.BEARISH)
    if calendar and any(item.is_high_impact for item in calendar):
        return f"{symbol}: yüksek etkili takvim riski aktif; destekleyici haberler fiyatı kovalamak için gerekçe sayılmamalı."
    if bullish > bearish and market_state and market_state.direction == Direction.BULLISH and market_state.near_resistance:
        return f"{symbol}: haber/makro kanıtlar mevcut yükselişi destekliyor ancak fiyat zaten %{market_state.change_percent:.2f} yükseldi ve dirence yakın; yeni BUY kovalamak yerine beklemek daha uygun."
    if bearish > bullish and market_state and market_state.direction == Direction.BEARISH and market_state.near_support:
        return f"{symbol}: haber/makro kanıtlar mevcut düşüşü destekliyor ancak fiyat zaten %{abs(market_state.change_percent):.2f} geriledi ve desteğe yakın; yeni SELL kovalamak yerine beklemek daha uygun."
    if bullish > bearish:
        return f"{symbol}: mevcut haber/makro kanıtların net etkisi destekleyici; giriş zamanlaması yine teknik direnç ve risk kontrollerine göre doğrulanmalı."
    if bearish > bullish:
        return f"{symbol}: mevcut haber/makro kanıtların net etkisi negatif; teknik destek ve risk kontrolleri belirleyici olmaya devam ediyor."
    return f"{symbol}: mevcut zaman damgalı kanıtlardan yönsel bir haber/makro avantajı oluşmadı."


def _parse_rss_timestamp(value: str) -> datetime | None:
    try:
        parsed = parsedate_to_datetime(value)
        return parsed.astimezone(UTC) if parsed.tzinfo else None
    except (TypeError, ValueError):
        return None


def _parse_provider_timestamp(value: object) -> datetime | None:
    if not value:
        return None
    raw = str(value).replace("Z", "+00:00")
    try:
        timestamp = datetime.fromisoformat(raw)
        return timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp.astimezone(UTC)
    except ValueError:
        return None


def _string_or_none(value: object) -> str | None:
    return str(value) if value is not None and str(value).strip() else None


def _same_event(left: SemanticAssessment, right: SemanticAssessment) -> bool:
    if left.event_type.lower() != right.event_type.lower():
        return False
    if abs((left.article.published_at - right.article.published_at).total_seconds()) > 24 * 3600:
        return False
    return _similarity(left.article.headline, right.article.headline) >= 0.55


def _similarity(first: str, second: str) -> float:
    first_words = set(re.findall(r"[a-z0-9]+", first.lower()))
    second_words = set(re.findall(r"[a-z0-9]+", second.lower()))
    return len(first_words & second_words) / len(first_words | second_words) if first_words or second_words else 0.0


def _merge_impacts(group: Sequence[SemanticAssessment]) -> tuple[AssetImpact, ...]:
    merged: dict[tuple[str, Direction], list[AssetImpact]] = {}
    for assessment in group:
        for impact in assessment.impacts:
            merged.setdefault((impact.asset, impact.direction), []).append(impact)
    return tuple(AssetImpact(asset, direction, round(sum(item.strength for item in values) / len(values)), values[0].rationale) for (asset, direction), values in merged.items())


def _event_id(group: Sequence[SemanticAssessment]) -> str:
    return re.sub(r"[^a-z0-9]+", "-", f"{group[0].event_type}-{group[0].article.published_at.date()}").strip("-")


def _relevant_assets(symbol: str) -> tuple[str, ...]:
    base = [symbol, "DXY", "US10Y", "VIX", "WTI", "BRENT", "XAU/USD", "XAG/USD"]
    if "/" in symbol:
        base.extend(symbol.split("/"))
    return tuple(dict.fromkeys(base))


def _matches_symbol(assets: Sequence[str], symbol: str) -> bool:
    tokens = set(symbol.replace("/", " ").split()) | {symbol}
    return bool(tokens.intersection(item.upper() for item in assets))


def _fresh_observation(item: MacroObservation, now: datetime) -> bool:
    return now - item.observed_at <= timedelta(hours=24)


def _strength(item: MacroObservation) -> int:
    return min(100, max(15, round(abs(item.change_percent) * 35)))
