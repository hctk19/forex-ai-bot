"""Auditable News & Macro Intelligence for the V2 market analyst.

This module is analysis-only.  It collects source-attributed headlines,
normalizes economic-calendar events, groups duplicate coverage into events,
and produces evidence for a later decision engine.  It never creates an order
and never invents news when a source or semantic interpretation is unavailable.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from enum import Enum
from pathlib import Path
from typing import Iterable, Mapping, Protocol, Sequence
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from .openai_usage import TokenUsageAccumulator
from .openai_gateway import OpenAIBudgetBlocked, OpenAIGateway, OpenAIStage


LOG = logging.getLogger("market_analyst.news_ai")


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


class NewsHealthState(str, Enum):
    SOURCES_UNAVAILABLE = "SOURCES_UNAVAILABLE"
    NO_RELEVANT_NEWS = "NO_RELEVANT_NEWS"
    CURRENT_NEWS_FOUND = "CURRENT_NEWS_FOUND"


@dataclass(frozen=True)
class NewsFetchMetrics:
    articles_fetched: int = 0
    articles_fresh: int = 0
    articles_expired: int = 0
    articles_parse_failed: int = 0
    sources_total: int = 0
    sources_succeeded: int = 0
    sources_failed: int = 0


@dataclass(frozen=True)
class NewsSourceBatch:
    articles: Sequence["SourceArticle"]
    health: NewsHealthState
    metrics: NewsFetchMetrics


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

    @property
    def canonical_url(self) -> str:
        """Compatibility name for the source-attributed canonical article URL."""
        return self.url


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
class SemanticBatchResult:
    """One atomic semantic batch result; failed batches have no assessments."""

    assessments: tuple[SemanticAssessment, ...]
    successful: bool
    api_called: bool = False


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
    source_health: NewsHealthState = NewsHealthState.NO_RELEVANT_NEWS
    source_metrics: NewsFetchMetrics = field(default_factory=NewsFetchMetrics)


class NewsSource(Protocol):
    def fetch(self) -> Sequence[SourceArticle]:
        """Return source-attributed articles with timestamps, or raise a source error."""


class SemanticInterpreter(Protocol):
    def assess(self, article: SourceArticle, assets: Sequence[str]) -> SemanticAssessment | None:
        """Return structured semantic evidence; None means no trustworthy interpretation."""

    def assess_batch(
        self, articles: Sequence[SourceArticle], assets: Sequence[str],
    ) -> Sequence[SemanticAssessment]:
        """Return one independently structured result per trustworthy article."""


# Every URL below is published from the named institution's own RSS directory
# or RSS subscription page. Environment feeds extend these defaults unless
# NEWS_RSS_MODE=override is explicitly selected.
DEFAULT_NEWS_FEEDS: tuple[tuple[str, str], ...] = (
    ("Federal Reserve Monetary Policy", "https://www.federalreserve.gov/feeds/press_monetary.xml"),
    ("Federal Reserve Speeches", "https://www.federalreserve.gov/feeds/speeches.xml"),
    ("European Central Bank", "https://www.ecb.europa.eu/rss/press.html"),
    ("Bank of England", "https://www.bankofengland.co.uk/rss/news"),
    ("Bank of Japan", "https://www.boj.or.jp/en/rss/whatsnew.xml"),
    ("Bank of Canada", "https://www.bankofcanada.ca/content_type/press-releases/feed/"),
    ("Reserve Bank of Australia", "https://www.rba.gov.au/rss/rss-cb-media-releases.xml"),
    ("Swiss National Bank Monetary Policy", "https://www.snb.ch/public/rss/en/mopo"),
    ("U.S. Energy Information Administration", "https://www.eia.gov/rss/press_rss.xml"),
)


def configured_news_feeds(value: str | None = None, *, mode: str | None = None) -> tuple[tuple[str, str], ...]:
    raw = os.getenv("NEWS_RSS_URLS", "") if value is None else value
    configured: list[tuple[str, str]] = []
    for item in (part.strip() for part in raw.split(",")):
        if not item:
            continue
        name, separator, url = item.partition("|")
        configured.append(((name.strip() if separator else url or name).strip(), (url if separator else name).strip()))
    selected_mode = (mode or os.getenv("NEWS_RSS_MODE", "extend")).strip().casefold()
    feeds = configured if selected_mode == "override" else [*DEFAULT_NEWS_FEEDS, *configured]
    deduped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name, url in feeds:
        key = url.strip().rstrip("/").casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append((name, url))
    return tuple(deduped)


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
        return parse_feed(payload, self.source_name)[0]

    def fetch_with_metrics(self) -> tuple[tuple[SourceArticle, ...], int]:
        request = Request(self.feed_url, headers={"User-Agent": "ForexAIAnalyst/2.0"})
        with urlopen(request, timeout=self.timeout_seconds) as response:
            payload = response.read()
        return parse_feed(payload, self.source_name)


class FinancialModelingPrepCalendarSource:
    """FMP economic calendar adapter returning source-attributed V2 events."""

    BASE_URL = "https://financialmodelingprep.com/stable/economic-calendar"
    last_fetch_verified = False

    def __init__(self, api_key: str | None = None, timeout_seconds: int = 15) -> None:
        self.api_key = api_key or os.getenv("FMP_API_KEY", "").strip()
        self.timeout_seconds = timeout_seconds

    def fetch(self, start: datetime, end: datetime) -> Sequence[EconomicEvent]:
        self.last_fetch_verified = False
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
        complete = True
        events: list[EconomicEvent] = []
        for item in payload:
            if not isinstance(item, Mapping):
                complete = False
                continue
            scheduled_at = _parse_provider_timestamp(item.get("date") or item.get("datetime"))
            if scheduled_at is None:
                complete = False
                continue
            currency = str(item.get("currency") or "").upper()
            country = str(item.get("country") or item.get("countryLabel") or "").upper()
            affected = tuple(token for token in (currency, country) if token)
            if not affected or str(item.get('impact') or item.get('importance') or '').lower() not in {'low', 'medium', 'high'}:
                complete = False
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
        self.last_fetch_verified = complete
        return tuple(events)


class OpenAISemanticInterpreter:
    """Optional structured interpreter.  It is never a data source or risk override."""

    def __init__(
        self, api_key: str | None = None, model: str | None = None, *, client=None,
        gateway: OpenAIGateway | None = None,
    ) -> None:
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "").strip()
        self.model = model or os.getenv(
            "NEWS_AI_MODEL", os.getenv("OPENAI_NEWS_MODEL", "gpt-5-mini"),
        )
        self._client_override = client
        self._usage = TokenUsageAccumulator()
        self._standalone_gateway = gateway is None
        # Production injects the scan-shared persistent gateway from app.py.
        # Standalone/test callers still go through a gateway, isolated from the
        # live daily budget database.
        standalone_database = Path(tempfile.gettempdir()) / f"openai_gateway_{uuid.uuid4().hex}.db"
        self.gateway = gateway or OpenAIGateway(standalone_database)

    def assess(self, article: SourceArticle, assets: Sequence[str]) -> SemanticAssessment | None:
        if not self.api_key:
            return None
        if self._standalone_gateway:
            self.gateway.begin_scan("standalone", f"news-single-{id(article)}")
        prompt = build_semantic_prompt(article, assets)
        response = None
        before = self.gateway.stage_calls(OpenAIStage.NEWS_AI)
        try:
            client = self._client()
            response = self.gateway.responses_create(
                stage=OpenAIStage.NEWS_AI, model=self.model,
                operation="semantic_news_single", client=client,
                request_kwargs={
                    "model": self.model, "input": prompt, "store": False,
                    "reasoning": {"effort": "minimal"},
                    "text": {"verbosity": "low", "format": {"type": "json_schema", "name": "news_assessment", "strict": True, "schema": _semantic_item_schema(assets)}},
                },
            )
            self._usage.record(response)
            payload = json.loads(response.output_text)
            return _semantic_assessment(article, payload)
        except Exception:
            if response is None and self.gateway.stage_calls(OpenAIStage.NEWS_AI) > before:
                self._usage.record(None)
            return None

    def assess_batch(
        self, articles: Sequence[SourceArticle], assets: Sequence[str],
    ) -> Sequence[SemanticAssessment]:
        """Interpret all new articles in one Responses API request."""
        return self.assess_batch_result(articles, assets).assessments

    def assess_batch_result(
        self,
        articles: Sequence[SourceArticle],
        assets: Sequence[str],
        article_ids: Sequence[str] | None = None,
    ) -> SemanticBatchResult:
        """Interpret a strict, identity-addressed batch as one atomic request."""
        articles = tuple(articles)
        if not self.api_key or not articles:
            return SemanticBatchResult((), False, False)
        if self._standalone_gateway:
            self.gateway.begin_scan("standalone", f"news-batch-{id(articles)}")
        identifiers = tuple(article_ids or (str(index) for index in range(len(articles))))
        if len(identifiers) != len(articles) or len(set(identifiers)) != len(identifiers):
            LOG.warning(
                "NEWS_AI_ERROR | model=%s | http_status=unavailable | "
                "error_type=BatchIdentityError | error_code=INVALID_ARTICLE_IDS | "
                "error_param=article_ids | error_message=Batch article IDs are not unique and complete. | "
                "request_id=unavailable",
                self.model,
            )
            return SemanticBatchResult((), False, False)
        response = None
        before = self.gateway.stage_calls(OpenAIStage.NEWS_AI)
        try:
            response = self.gateway.responses_create(
                stage=OpenAIStage.NEWS_AI, model=self.model,
                operation="semantic_news_batch", client=self._client(),
                request_kwargs={
                    "model": self.model,
                    "input": build_semantic_batch_prompt(articles, assets, identifiers),
                    "store": False,
                    "reasoning": {"effort": "minimal"},
                    "text": {"verbosity": "low", "format": {
                        "type": "json_schema", "name": "news_assessment_batch",
                        "strict": True,
                        "schema": _semantic_batch_schema(assets, identifiers),
                    }},
                },
            )
            self._usage.record(response)
            payload = json.loads(response.output_text)
            raw_articles = payload.get("articles") if isinstance(payload, Mapping) else None
            if not isinstance(raw_articles, list):
                raise ValueError("Structured response has no articles array.")
            returned_ids = [
                str(item.get("article_id", "")) if isinstance(item, Mapping) else ""
                for item in raw_articles
            ]
            expected = set(identifiers)
            if (
                len(raw_articles) != len(identifiers)
                or len(set(returned_ids)) != len(returned_ids)
                or set(returned_ids) != expected
            ):
                raise ValueError("Structured response article IDs are missing, duplicate, or unexpected.")
            articles_by_id = dict(zip(identifiers, articles))
            payload_by_id = {str(item["article_id"]): item for item in raw_articles}
            assessments = tuple(
                _semantic_assessment(articles_by_id[identifier], payload_by_id[identifier])
                for identifier in identifiers
            )
            return SemanticBatchResult(assessments, True, True)
        except Exception as exc:
            api_called = self.gateway.stage_calls(OpenAIStage.NEWS_AI) > before
            if response is None and api_called:
                self._usage.record(None)
            if not isinstance(exc, OpenAIBudgetBlocked):
                _log_news_ai_error(self.model, exc)
            return SemanticBatchResult((), False, api_called)

    def usage_checkpoint(self):
        return self._usage.checkpoint()

    def usage_since(self, checkpoint, *, api_calls: int):
        return self._usage.since(checkpoint, api_calls=api_calls)

    def _client(self):
        if self._client_override is not None:
            return self._client_override
        from openai import OpenAI
        return OpenAI(api_key=self.api_key)


def build_semantic_prompt(article: SourceArticle, assets: Sequence[str]) -> str:
    return (
        _semantic_prompt_prefix(assets) + "\n\n"
        f"Source: {_prompt_text(article.source, 120)}\nPublished: {article.published_at.isoformat()}\n"
        f"Headline: {_prompt_text(article.headline, 320)}\nSummary: {_prompt_text(article.summary, 1600)}"
    )


def build_semantic_batch_prompt(
    articles: Sequence[SourceArticle], assets: Sequence[str],
    article_ids: Sequence[str] | None = None,
) -> str:
    identifiers = tuple(article_ids or (str(index) for index in range(len(articles))))
    dynamic_payload = [
        {
            "article_id": identifiers[index],
            "source": _prompt_text(article.source, 120),
            "published_at": article.published_at.isoformat(),
            "headline": _prompt_text(article.headline, 320),
            "summary": _prompt_text(article.summary, 1600),
        }
        for index, article in enumerate(articles)
    ]
    return (
        _semantic_prompt_prefix(assets)
        + " Return exactly one result for each supplied article_id.\n\nARTICLES_JSON:\n"
        + json.dumps(dynamic_payload, ensure_ascii=False, separators=(",", ":"))
    )


def _semantic_prompt_prefix(assets: Sequence[str]) -> str:
    return (
        "Interpret only the supplied news articles. Do not invent facts, prices, or events. "
        "Assess every article independently and return UNKNOWN/NEUTRAL if an impact cannot be "
        "justified. The output is evidence for a human market analyst, never an instruction "
        "to trade. Respond in Turkish. Use concise, professional trading language. "
        "Do not translate instrument symbols, indicator names, timeframe names, or standard "
        f"market abbreviations unnecessarily. Allowed assets: {', '.join(assets)}."
    )


def _prompt_text(value: object, maximum: int) -> str:
    return " ".join(str(value or "").split())[:maximum]


def _semantic_item_schema(assets: Sequence[str]) -> dict[str, object]:
    return {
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


def _semantic_batch_schema(
    assets: Sequence[str], article_ids: Sequence[str],
) -> dict[str, object]:
    identifiers = tuple(article_ids)
    item = _semantic_item_schema(assets)
    item["required"] = ["article_id", *item["required"]]
    item["properties"] = {
        "article_id": {"type": "string", "enum": list(identifiers)},
        **item["properties"],
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["articles"],
        "properties": {
            "articles": {
                "type": "array", "minItems": len(identifiers),
                "maxItems": len(identifiers), "items": item,
            },
        },
    }


def _log_news_ai_error(model: str, exc: Exception) -> None:
    body = getattr(exc, "body", None)
    if isinstance(body, Mapping) and isinstance(body.get("error"), Mapping):
        body = body["error"]
    body = body if isinstance(body, Mapping) else {}
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", {}) or {}
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None)
    error_type = getattr(exc, "type", None) or body.get("type") or type(exc).__name__
    error_code = getattr(exc, "code", None) or body.get("code") or "unavailable"
    error_param = getattr(exc, "param", None) or body.get("param") or "unavailable"
    message = getattr(exc, "message", None) or body.get("message") or str(exc)
    request_id = (
        getattr(exc, "request_id", None)
        or (headers.get("x-request-id") if hasattr(headers, "get") else None)
        or "unavailable"
    )
    LOG.warning(
        "NEWS_AI_ERROR | model=%s | http_status=%s | error_type=%s | "
        "error_code=%s | error_param=%s | error_message=%s | request_id=%s",
        _safe_openai_diagnostic(model), status if status is not None else "unavailable",
        _safe_openai_diagnostic(error_type), _safe_openai_diagnostic(error_code),
        _safe_openai_diagnostic(error_param), _safe_openai_diagnostic(message, maximum=500),
        _safe_openai_diagnostic(request_id),
    )


def _safe_openai_diagnostic(value: object, *, maximum: int = 160) -> str:
    text = re.sub(r"[\r\n|]+", " ", str(value or "unavailable"))
    text = re.sub(r"\bsk-[A-Za-z0-9_-]+", "[REDACTED]", text, flags=re.IGNORECASE)
    text = re.sub(r"(?i)\b(authorization|api[_ -]?key)\s*[:=]\s*\S+", r"\1=[REDACTED]", text)
    return re.sub(r"\s+", " ", text).strip()[:maximum] or "unavailable"


def _semantic_assessment(
    article: SourceArticle, payload: Mapping[str, object],
) -> SemanticAssessment:
    impacts = tuple(
        AssetImpact(
            str(item["asset"]), Direction(str(item["direction"])),
            int(item["strength"]), str(item["rationale"]),
        )
        for item in payload["impacts"]
    )
    return SemanticAssessment(
        article, str(payload["event_type"]), str(payload["summary"]),
        impacts, int(payload["confidence"]),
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
        source_health: NewsHealthState | None = None,
        source_metrics: NewsFetchMetrics | None = None,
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
        effective_health = source_health or (
            NewsHealthState.CURRENT_NEWS_FOUND if articles else NewsHealthState.NO_RELEVANT_NEWS
        )
        if effective_health == NewsHealthState.SOURCES_UNAVAILABLE:
            notes.append("Haber kaynaklarına erişilemedi; güncel haber değerlendirmesi sınırlı.")
        elif not selected:
            notes.append("Kaynaklar kontrol edildi; ilgili güncel haber bulunmadı.")
        elif assessments is None and not interpreter:
            notes.append("Semantik yorumlayıcı yapılandırılmadı; kaynak makaleler yön çıkarımı yapılmadan korundu.")
        if not observations:
            notes.append("Zaman damgalı makro gözlem sağlanmadı.")
        if market_state is None:
            notes.append("Gün içi fiyat durumu sağlanmadı; haberler mevcut hareket veya yakın bölgelerle karşılaştırılamıyor.")
        narrative = build_intraday_narrative(symbol, impacts, macro, related_calendar, market_state)
        context_health = (
            NewsHealthState.CURRENT_NEWS_FOUND if events else
            NewsHealthState.SOURCES_UNAVAILABLE if effective_health == NewsHealthState.SOURCES_UNAVAILABLE else
            NewsHealthState.NO_RELEVANT_NEWS
        )
        return NewsMacroContext(
            symbol, bool(events or macro or related_calendar), impacts, macro,
            related_calendar, events, market_state, narrative, tuple(notes),
            context_health, source_metrics or NewsFetchMetrics(),
        )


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


def parse_feed(payload: bytes | str, source_name: str) -> tuple[tuple[SourceArticle, ...], int]:
    """Parse RSS 2.0, RSS 1.0/RDF and Atom without inventing timestamps."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return (), 1
    entries = [node for node in root.iter() if _local_name(node.tag) in {"item", "entry"}]
    articles: list[SourceArticle] = []
    failed = 0
    for entry in entries:
        title = _child_text(entry, "title")
        url = _entry_url(entry)
        published_raw = next((
            _child_text(entry, name) for name in ("pubDate", "published", "updated", "date")
            if _child_text(entry, name)
        ), "")
        published = _parse_feed_timestamp(published_raw)
        summary = next((
            _child_text(entry, name) for name in ("description", "summary", "content")
            if _child_text(entry, name)
        ), "")
        if not title or not url or published is None:
            failed += 1
            continue
        cleaned = re.sub(r"<[^>]+>", " ", summary)
        articles.append(SourceArticle(title, source_name, url, published, re.sub(r"\s+", " ", cleaned).strip()))
    unique = {(item.url, item.headline, item.published_at): item for item in articles}
    return tuple(unique.values()), failed


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1]


def _child_text(node: ET.Element, name: str) -> str:
    for child in node:
        if _local_name(child.tag) == name:
            return "".join(child.itertext()).strip()
    return ""


def _entry_url(node: ET.Element) -> str:
    for child in node:
        if _local_name(child.tag) != "link":
            continue
        href = str(child.attrib.get("href", "")).strip()
        relation = str(child.attrib.get("rel", "alternate")).casefold()
        if href and relation in {"", "alternate"}:
            return href
        text = "".join(child.itertext()).strip()
        if text:
            return text
    return ""


def _parse_feed_timestamp(value: str) -> datetime | None:
    parsed = _parse_rss_timestamp(value)
    if parsed is not None:
        return parsed
    try:
        timestamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return timestamp.replace(tzinfo=UTC) if timestamp.tzinfo is None else timestamp.astimezone(UTC)
    except (TypeError, ValueError):
        return None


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

