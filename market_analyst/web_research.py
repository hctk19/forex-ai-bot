"""Conditional OpenAI web research for already-valid A/A+ trade candidates."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from .models import (
    Decision, MarketAnalysis, SetupQuality, TradeWebBias, TradeWebResearch,
    TradeWebResearchStatus, TradeWebSourceItem, TradeWebStance,
)
from .openai_usage import TokenUsageAccumulator
from .openai_gateway import OpenAIBudgetBlocked, OpenAIGateway, OpenAIStage


LOG = logging.getLogger("market_analyst.web_research")


@dataclass(frozen=True)
class TradeWebResearchResult:
    research: TradeWebResearch
    cache_hit: bool
    api_called: bool


class OpenAITradeWebResearcher:
    """Uses the Responses API web_search tool only after deterministic hard gates."""

    def __init__(
        self, database_path: str | Path, *, api_key: str | None = None,
        model: str | None = None, client=None, gateway: OpenAIGateway | None = None,
    ) -> None:
        self.database_path = str(database_path)
        self.api_key = api_key if api_key is not None else os.getenv("OPENAI_API_KEY", "").strip()
        self.model = model or os.getenv("OPENAI_WEB_RESEARCH_MODEL", "gpt-5-mini")
        requested_context = os.getenv("OPENAI_WEB_SEARCH_CONTEXT_SIZE", "low").strip().lower()
        self.search_context_size = requested_context if requested_context in {"low", "medium", "high"} else "low"
        self.enabled = _enabled("AI_WEB_RESEARCH_ENABLED", True)
        self.for_a = _enabled("AI_WEB_RESEARCH_FOR_A", True)
        self.for_a_plus = _enabled("AI_WEB_RESEARCH_FOR_A_PLUS", True)
        self.cache_seconds = max(1, int(os.getenv("AI_WEB_RESEARCH_CACHE_SEC", "1800")))
        self._client_override = client
        self._standalone_gateway = gateway is None
        self.gateway = gateway or OpenAIGateway(self.database_path)
        self._metrics = {
            "candidates": 0, "cache_hits": 0, "search_calls": 0,
            "supportive": 0, "contradictory": 0, "mixed": 0,
            "no_relevant_info": 0, "unavailable": 0,
        }
        self._usage = TokenUsageAccumulator()
        self._initialize()

    def should_research(self, analysis: MarketAnalysis) -> bool:
        if not self.enabled or analysis.decision not in {Decision.BUY, Decision.SELL}:
            return False
        if analysis.setup_quality == SetupQuality.A:
            return self.for_a
        if analysis.setup_quality == SetupQuality.A_PLUS:
            return self.for_a_plus
        return False

    def research_candidate(self, analysis: MarketAnalysis) -> TradeWebResearchResult:
        if analysis.decision not in {Decision.BUY, Decision.SELL}:
            raise ValueError("Web research accepts BUY/SELL candidates only.")
        if analysis.setup_quality not in {SetupQuality.A, SetupQuality.A_PLUS}:
            raise ValueError("Web research accepts A/A+ candidates only.")
        if self._standalone_gateway:
            self.gateway.begin_scan("standalone", f"web-{analysis.asset}-{analysis.created_at.isoformat()}")
        self._metrics["candidates"] += 1
        snapshot = web_research_snapshot(analysis)
        fingerprint = _fingerprint(snapshot, self.cache_seconds)
        cached = self._read_cache(fingerprint)
        if cached is not None:
            self._metrics["cache_hits"] += 1
            self._count(cached)
            return TradeWebResearchResult(cached, True, False)
        if not self.enabled or not self.api_key:
            research = unavailable_research("Güncel web araştırması kullanılamadı.")
            self._count(research)
            return TradeWebResearchResult(research, False, False)
        response = None
        before = self.gateway.stage_calls(OpenAIStage.WEB_RESEARCH)
        try:
            client = self._client_override or self._create_client()
            response = self.gateway.responses_create(
                stage=OpenAIStage.WEB_RESEARCH, model=self.model,
                operation="candidate_web_research", client=client,
                request_kwargs={
                    "model": self.model,
                    "max_output_tokens": max(800, int(os.getenv(
                        "OPENAI_WEB_MAX_OUTPUT_TOKENS_PER_CALL", "4500",
                    ))),
                    "tools": [{
                        "type": "web_search",
                        "search_context_size": self.search_context_size,
                    }],
                    "tool_choice": "auto",
                    "include": ["web_search_call.action.sources"],
                    "input": build_web_research_prompt(snapshot),
                    "store": False,
                    "text": {"format": {
                        "type": "json_schema", "name": "trade_web_research",
                        "strict": True, "schema": web_research_schema(),
                    }},
                },
            )
            self._metrics["search_calls"] += 1
            self._usage.record(response)
            payload = json.loads(response.output_text)
            retrieved = _retrieved_sources(response)
            research = _research_from_payload(payload, retrieved)
            self._write_cache(fingerprint, research)
        except Exception as exc:
            api_called = self.gateway.stage_calls(OpenAIStage.WEB_RESEARCH) > before
            if response is None and api_called:
                self._metrics["search_calls"] += 1
                self._usage.record(None)
            if not isinstance(exc, OpenAIBudgetBlocked):
                LOG.warning("WEB_RESEARCH_ERROR | error_type=%s | model=%s", type(exc).__name__, self.model)
            research = unavailable_research("Güncel web araştırmasına erişilemedi.")
        self._count(research)
        return TradeWebResearchResult(
            research, False,
            self.gateway.stage_calls(OpenAIStage.WEB_RESEARCH) > before,
        )

    def metrics(self) -> Mapping[str, int]:
        metrics = dict(self._metrics)
        usage = self._usage.totals(api_calls=metrics["search_calls"])
        metrics.update({
            "input_tokens": usage.input_tokens,
            "cached_input_tokens": usage.cached_input_tokens,
            "output_tokens": usage.output_tokens,
        })
        return metrics

    def _create_client(self):
        from openai import OpenAI
        return OpenAI(api_key=self.api_key)

    def _count(self, research: TradeWebResearch) -> None:
        if research.status == TradeWebResearchStatus.UNAVAILABLE:
            self._metrics["unavailable"] += 1
        elif research.status == TradeWebResearchStatus.NO_RELEVANT_CURRENT_INFO:
            self._metrics["no_relevant_info"] += 1
        elif research.overall_web_bias == TradeWebBias.SUPPORTS:
            self._metrics["supportive"] += 1
        elif research.overall_web_bias == TradeWebBias.CONTRADICTS:
            self._metrics["contradictory"] += 1
        elif research.overall_web_bias == TradeWebBias.MIXED:
            self._metrics["mixed"] += 1

    def _initialize(self) -> None:
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS trade_web_research_cache (
                fingerprint TEXT PRIMARY KEY,created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,payload TEXT NOT NULL)"""
            )

    def _read_cache(self, fingerprint: str) -> TradeWebResearch | None:
        with closing(sqlite3.connect(self.database_path)) as connection:
            row = connection.execute(
                "SELECT expires_at,payload FROM trade_web_research_cache WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
        if not row or datetime.fromisoformat(row[0]) <= datetime.now(UTC):
            return None
        try:
            return _research_from_stored(json.loads(row[1]))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None

    def _write_cache(self, fingerprint: str, research: TradeWebResearch) -> None:
        now = datetime.now(UTC)
        payload = json.dumps(asdict(research), default=_json_default, ensure_ascii=False)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO trade_web_research_cache(fingerprint,created_at,expires_at,payload)
                VALUES(?,?,?,?) ON CONFLICT(fingerprint) DO UPDATE SET
                created_at=excluded.created_at,expires_at=excluded.expires_at,payload=excluded.payload""",
                (fingerprint, now.isoformat(), (now + timedelta(seconds=self.cache_seconds)).isoformat(), payload),
            )


def web_research_schema() -> dict[str, object]:
    source_fields = {
        "title": {"type": "string"}, "publisher": {"type": "string"},
        "url": {"type": "string"}, "published_at": {"type": ["string", "null"]},
        "relevance": {"type": "string"},
        "stance": {"type": "string", "enum": [item.value for item in TradeWebStance]},
    }
    fields = {
        "status": {"type": "string", "enum": [item.value for item in TradeWebResearchStatus]},
        "summary": {"type": "string"},
        "supports_trade": {"type": "array", "items": {"type": "string"}},
        "contradicts_trade": {"type": "array", "items": {"type": "string"}},
        "critical_risks": {"type": "array", "items": {"type": "string"}},
        "upcoming_events": {"type": "array", "items": {"type": "string"}},
        "source_items": {"type": "array", "items": {
            "type": "object", "additionalProperties": False,
            "required": list(source_fields), "properties": source_fields,
        }},
        "freshness_assessment": {"type": "string"},
        "overall_web_bias": {"type": "string", "enum": [item.value for item in TradeWebBias]},
        "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
    }
    return {"type": "object", "additionalProperties": False, "required": list(fields), "properties": fields}


def web_research_snapshot(analysis: MarketAnalysis) -> dict[str, object]:
    idea = analysis.trade_idea
    validation = analysis.trade_plan_validation
    if idea is None or validation is None or not validation.is_valid:
        raise ValueError("Web research requires a validated deterministic trade plan.")
    return {
        "symbol": analysis.asset, "direction": analysis.decision.value,
        "candidate_created_at": analysis.created_at.isoformat(),
        "quality": analysis.setup_quality.value, "regime": analysis.regime.value,
        "entry": [idea.entry_low, idea.entry_high], "sl": idea.invalidation,
        "targets": list(idea.targets), "reference_price": validation.reference_price,
        "news_macro": _compact_text(
            analysis.review_context.get("news_macro_narrative"), 1200,
        ),
        "calendar": list(analysis.review_context.get("economic_calendar_events", ()))[:8],
        "major_evidence": {
            "for": [_compact_text(item.summary, 300) for item in analysis.reasons_for[:6]],
            "against": [_compact_text(item.summary, 300) for item in analysis.reasons_against[:6]],
        },
        "signal_safety": analysis.review_context.get("signal_safety", {}),
        "correlation": analysis.review_context.get("correlation_evidence", {}),
        "session": analysis.review_context.get("session", {}),
        "data_integrity": analysis.review_context.get("data_integrity", {}),
    }


def build_web_research_prompt(snapshot: Mapping[str, object]) -> str:
    symbol = str(snapshot["symbol"])
    return (
        "Use web search now. This is current-event validation for an already-created deterministic "
        "trade candidate; never create, reverse, or change the trade or its levels. Respond in Turkish "
        "with concise professional trader language. Investigate the last few hours, current trading "
        "day, already-priced market reaction and upcoming high-impact events relevant to the trade "
        "horizon. Search both sides of the thesis instead of collecting only confirming headlines. "
        "Prefer official central "
        "banks, government/statistical agencies, EIA, recognized newswires and reputable financial "
        "publications. Do not invent headlines, URLs, publication times, events or claims. Include a "
        "source only when web search actually returned it; published_at must be null unless the source "
        "provides it. Distinguish NO_RELEVANT_CURRENT_INFO from UNAVAILABLE. Assess source quality, "
        "freshness, direct relevance, market impact and magnitude; one weak headline is not an automatic "
        "rejection. Explicitly distinguish a fresh catalyst from stale background information and state "
        "whether the reported move may already be priced in. Evaluate central-bank/rate, yield, currency, "
        "risk-sentiment, supply/demand, geopolitical and scheduled-event channels that actually apply.\n\n"
        f"Instrument-specific scope: {_instrument_scope(symbol)}\n\n"
        "Deterministic candidate JSON:\n"
        + json.dumps(snapshot, default=_json_default, ensure_ascii=False, sort_keys=True)
    )


def _instrument_scope(symbol: str) -> str:
    if symbol == "XAU/USD":
        return "USD, Fed, US yields, inflation/rates, geopolitics and material gold developments."
    if symbol == "XAG/USD":
        return "USD, Fed, US yields, industrial demand, China activity, risk sentiment and material silver developments."
    if symbol in {"WTI", "BRENT"}:
        return "OPEC/OPEC+, EIA, inventories, supply disruptions, sanctions, geopolitics and demand shocks."
    if symbol == "NATGAS":
        return "EIA storage, US weather, LNG flows, production, pipeline outages and seasonal demand."
    if symbol in {"NAS100", "SPX500", "US30"}:
        return "Fed, US yields, major US macro data, market-wide equity/technology and geopolitical risk."
    if symbol == "AUS200":
        return "RBA, AUD, China growth, iron ore/commodities, major Australian macro data and ASX-wide risk sentiment."
    if symbol == "GER40":
        return "ECB, euro-area yields/data, EUR, German industry and DAX-wide risk sentiment."
    if symbol == "UK100":
        return "BoE, GBP, UK yields/data, global commodities and FTSE-wide risk sentiment."
    if "/" in symbol:
        base, quote_currency = symbol.split("/", 1)
        extras = " Include BoJ policy, Japanese yields and intervention risk." if "JPY" in {base, quote_currency} else ""
        return f"Latest {base} and {quote_currency} macro data, both central banks, yields and risk sentiment.{extras}"
    return f"Only current macro, policy and scheduled-event risks directly material to {symbol}."


def _compact_text(value: object, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _retrieved_sources(response) -> dict[str, Mapping[str, object]]:
    retrieved: dict[str, Mapping[str, object]] = {}
    for item in _sequence(_get(response, "output", ())):
        if str(_get(item, "type", "")) != "web_search_call":
            continue
        action = _get(item, "action", {})
        for source in _sequence(_get(action, "sources", ())):
            url = str(_get(source, "url", "")).strip()
            if url:
                retrieved[_canonical_url(url)] = {
                    "url": url, "title": str(_get(source, "title", "")).strip(),
                }
    return retrieved


def _research_from_payload(payload: Mapping[str, object], retrieved: Mapping[str, Mapping[str, object]]) -> TradeWebResearch:
    status = TradeWebResearchStatus(str(payload["status"]))
    source_items: list[TradeWebSourceItem] = []
    for item in _sequence(payload.get("source_items", ())):
        if not isinstance(item, Mapping):
            continue
        canonical = _canonical_url(str(item.get("url", "")))
        actual = retrieved.get(canonical)
        if actual is None:
            continue
        title = str(item.get("title") or actual.get("title") or "").strip()
        publisher = str(item.get("publisher") or urlsplit(str(actual["url"])).netloc).strip()
        if not title or not publisher:
            continue
        source_items.append(TradeWebSourceItem(
            title, publisher, str(actual["url"]), _optional_timestamp(item.get("published_at")),
            str(item.get("relevance", "")).strip(), TradeWebStance(str(item.get("stance", "NEUTRAL"))),
        ))
    if status == TradeWebResearchStatus.RESEARCHED and not source_items:
        return unavailable_research("Web araması tamamlandı ancak doğrulanabilir kaynak verisi alınamadı.")
    return TradeWebResearch(
        status, str(payload.get("summary", "")).strip(),
        _strings(payload.get("supports_trade")), _strings(payload.get("contradicts_trade")),
        _strings(payload.get("critical_risks")), _strings(payload.get("upcoming_events")),
        tuple(source_items), str(payload.get("freshness_assessment", "")).strip(),
        TradeWebBias(str(payload.get("overall_web_bias", "INSUFFICIENT"))),
        int(payload.get("confidence", 0)), datetime.now(UTC),
    )


def unavailable_research(summary: str) -> TradeWebResearch:
    return TradeWebResearch(
        TradeWebResearchStatus.UNAVAILABLE, summary, (), (), (), (), (),
        "Güncel kaynakların tazeliği doğrulanamadı.", TradeWebBias.INSUFFICIENT,
        0, datetime.now(UTC),
    )


def _research_from_stored(payload: Mapping[str, object]) -> TradeWebResearch:
    sources = tuple(TradeWebSourceItem(
        str(item["title"]), str(item["publisher"]), str(item["url"]),
        _optional_timestamp(item.get("published_at")), str(item["relevance"]),
        TradeWebStance(str(item["stance"])),
    ) for item in payload["source_items"])
    return TradeWebResearch(
        TradeWebResearchStatus(str(payload["status"])), str(payload["summary"]),
        _strings(payload["supports_trade"]), _strings(payload["contradicts_trade"]),
        _strings(payload["critical_risks"]), _strings(payload["upcoming_events"]), sources,
        str(payload["freshness_assessment"]), TradeWebBias(str(payload["overall_web_bias"])),
        int(payload["confidence"]), datetime.fromisoformat(str(payload["researched_at"])),
    )


def _fingerprint(snapshot: Mapping[str, object], cache_seconds: int) -> str:
    bucket = int(datetime.now(UTC).timestamp()) // cache_seconds
    candidate = {
        key: value for key, value in snapshot.items()
        if key != "candidate_created_at"
    }
    raw = json.dumps(
        {"bucket": bucket, "candidate": candidate}, default=_json_default,
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _canonical_url(url: str) -> str:
    try:
        parsed = urlsplit(url.strip())
        return urlunsplit((parsed.scheme.casefold(), parsed.netloc.casefold(), parsed.path.rstrip("/"), parsed.query, ""))
    except ValueError:
        return ""


def _optional_timestamp(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except ValueError:
        return None


def _strings(value: object) -> tuple[str, ...]:
    return tuple(str(item).strip() for item in _sequence(value) if str(item).strip())


def _sequence(value: object) -> Sequence[object]:
    return value if isinstance(value, Sequence) and not isinstance(value, (str, bytes)) else ()


def _get(value: object, name: str, default=None):
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


def _enabled(name: str, default: bool) -> bool:
    return os.getenv(name, str(default).lower()).strip().casefold() == "true"


def _json_default(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
