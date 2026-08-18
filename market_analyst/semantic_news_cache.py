"""Persistent, scan-global semantic interpretation cache for news articles."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .news_macro import AssetImpact, Direction, SemanticAssessment, SemanticInterpreter, SourceArticle
from .openai_usage import TokenUsage


@dataclass(frozen=True)
class SemanticNewsMetrics:
    articles: int
    unique_articles: int
    cache_hits: int
    openai_calls: int
    articles_analyzed: int = 0
    relevant_articles: int = 0
    input_tokens: int | None = 0
    cached_input_tokens: int | None = 0
    output_tokens: int | None = 0
    articles_failed: int = 0
    successful_calls: int = 0
    failed_calls: int = 0


@dataclass(frozen=True)
class SemanticNewsBatch:
    assessments: tuple[SemanticAssessment, ...]
    metrics: SemanticNewsMetrics


class PersistentSemanticNewsCache:
    """Interpret every unique article once and reuse the structured result."""

    def __init__(
        self,
        database_path: str | Path,
        interpreter: SemanticInterpreter | None,
        assets: Sequence[str],
    ) -> None:
        self.database_path = str(database_path)
        self.interpreter = interpreter
        self.assets = tuple(dict.fromkeys(assets))
        self._initialize()

    def interpret(self, articles: Sequence[SourceArticle]) -> SemanticNewsBatch:
        unique: dict[str, SourceArticle] = {}
        for article in articles:
            unique.setdefault(article_id(article), article)

        assessments: list[SemanticAssessment] = []
        cache_hits = 0
        openai_calls = 0
        articles_analyzed = 0
        articles_failed = 0
        successful_calls = 0
        failed_calls = 0
        relevant_articles = 0
        configured = bool(self.interpreter and getattr(self.interpreter, "api_key", ""))
        pending: list[tuple[str, SourceArticle]] = []
        usage_checkpoint = (
            self.interpreter.usage_checkpoint()
            if self.interpreter is not None and hasattr(self.interpreter, "usage_checkpoint")
            else None
        )
        for identifier, article in unique.items():
            cached = self._read(identifier, article)
            if cached is not None:
                cache_hits += 1
                if cached is not _UNAVAILABLE:
                    assessments.append(cached)
                continue
            if not article_is_relevant(article, self.assets):
                continue
            relevant_articles += 1
            if configured:
                pending.append((identifier, article))

        if pending and hasattr(self.interpreter, "assess_batch"):
            try:
                if hasattr(self.interpreter, "assess_batch_result"):
                    result = self.interpreter.assess_batch_result(
                        tuple(article for _, article in pending), self.assets,
                        tuple(identifier for identifier, _ in pending),
                    )
                    batch_results = tuple(result.assessments)
                    declared_success = bool(result.successful)
                    openai_calls = int(getattr(result, "api_called", True))
                else:
                    openai_calls = 1
                    batch_results = tuple(self.interpreter.assess_batch(
                        tuple(article for _, article in pending), self.assets,
                    ))
                    declared_success = True
            except Exception:
                batch_results = ()
                declared_success = False
            returned_ids = tuple(article_id(assessment.article) for assessment in batch_results)
            expected_ids = tuple(identifier for identifier, _ in pending)
            batch_succeeded = (
                declared_success
                and len(returned_ids) == len(expected_ids)
                and len(set(returned_ids)) == len(returned_ids)
                and set(returned_ids) == set(expected_ids)
            )
            if batch_succeeded:
                by_identifier = {
                    article_id(assessment.article): assessment
                    for assessment in batch_results
                }
                for identifier, article in pending:
                    assessment = by_identifier[identifier]
                    self._write(identifier, article, assessment)
                    assessments.append(assessment)
                articles_analyzed = len(pending)
                successful_calls = 1
            else:
                # Atomic batches are never partially cached or counted as analyzed.
                articles_failed = len(pending)
                failed_calls = 1
        else:
            for identifier, article in pending:
                openai_calls += 1
                try:
                    assessment = self.interpreter.assess(article, self.assets)
                except Exception:
                    assessment = None
                self._write(identifier, article, assessment)
                if assessment is not None:
                    assessments.append(assessment)
                    articles_analyzed += 1
                    successful_calls += 1
                else:
                    articles_failed += 1
                    failed_calls += 1

        usage = self._usage_since(usage_checkpoint, openai_calls)
        return SemanticNewsBatch(
            tuple(assessments),
            SemanticNewsMetrics(
                len(articles), len(unique), cache_hits, openai_calls,
                articles_analyzed, relevant_articles,
                usage.input_tokens, usage.cached_input_tokens, usage.output_tokens,
                articles_failed, successful_calls, failed_calls,
            ),
        )

    def _usage_since(self, checkpoint, api_calls: int) -> TokenUsage:
        if api_calls == 0:
            return TokenUsage(0, 0, 0)
        if self.interpreter is None or not hasattr(self.interpreter, "usage_since"):
            return TokenUsage(None, None, None)
        return self.interpreter.usage_since(checkpoint, api_calls=api_calls)

    def _read(self, identifier: str, article: SourceArticle):
        with closing(sqlite3.connect(self.database_path)) as connection:
            row = connection.execute(
                "SELECT interpreted_at,payload FROM semantic_news_cache WHERE article_id=?", (identifier,),
            ).fetchone()
        if not row:
            return None
        try:
            interpreted_at = datetime.fromisoformat(row[0])
            payload = json.loads(row[1])
            if payload.get("status") != "assessment":
                retry_seconds = max(1, int(os.getenv("OPENAI_UNAVAILABLE_RETRY_SEC", "1800")))
                if datetime.now(UTC) - interpreted_at >= timedelta(seconds=retry_seconds):
                    return None
                return _UNAVAILABLE
            impacts = tuple(
                AssetImpact(item["asset"], Direction(item["direction"]), int(item["strength"]), item["rationale"])
                for item in payload["impacts"]
            )
            return SemanticAssessment(
                article, payload["event_type"], payload["summary"], impacts, int(payload["confidence"]),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None

    def _write(self, identifier: str, article: SourceArticle, assessment: SemanticAssessment | None) -> None:
        if assessment is None:
            payload = {"status": "unavailable"}
        else:
            payload = {
                "status": "assessment",
                "event_type": assessment.event_type,
                "summary": assessment.summary,
                "confidence": assessment.confidence,
                "impacts": [
                    {
                        "asset": item.asset,
                        "direction": item.direction.value,
                        "strength": item.strength,
                        "rationale": item.rationale,
                    }
                    for item in assessment.impacts
                ],
            }
        now = datetime.now(UTC).isoformat()
        model = str(getattr(self.interpreter, "model", "unknown"))
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO semantic_news_cache
                (article_id,source,url,headline,published_at,interpreted_at,model,payload)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(article_id) DO UPDATE SET
                source=excluded.source,url=excluded.url,headline=excluded.headline,
                published_at=excluded.published_at,interpreted_at=excluded.interpreted_at,
                model=excluded.model,payload=excluded.payload""",
                (
                    identifier, article.source, article.url, article.headline,
                    article.published_at.isoformat(), now, model, json.dumps(payload),
                ),
            )

    def _initialize(self) -> None:
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS semantic_news_cache (
                article_id TEXT PRIMARY KEY,source TEXT NOT NULL,url TEXT NOT NULL,
                headline TEXT NOT NULL,published_at TEXT NOT NULL,interpreted_at TEXT NOT NULL,
                model TEXT NOT NULL,payload TEXT NOT NULL)"""
            )


def article_id(article: SourceArticle) -> str:
    canonical = canonical_url(article.url)
    content_hash = hashlib.sha256(
        _normalize_text(article.summary).encode("utf-8"),
    ).hexdigest()
    identity = "article:" + "|".join((
        _normalize_text(article.source), canonical,
        _normalize_text(article.headline),
        article.published_at.astimezone(UTC).isoformat(), content_hash,
    ))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def canonical_url(value: str) -> str:
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return ""
    if not parsed.scheme or not parsed.netloc:
        return ""
    filtered = [
        (key, val) for key, val in parse_qsl(parsed.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid"}
    ]
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), path, urlencode(sorted(filtered)), ""))


def article_is_relevant(article: SourceArticle, assets: Sequence[str]) -> bool:
    """Conservative deterministic pre-filter; macro false negatives are avoided."""
    text = _normalize_text(" ".join((article.source, article.headline, article.summary)))
    words = set(re.findall(r"[a-z0-9]+", text))
    # Very short or metadata-only entries stay eligible because rejecting them
    # would be less reliable than letting the semantic layer classify them.
    if len(words) < 5:
        return True
    if any(token in text for token in _MACRO_RELEVANCE_TERMS):
        return True
    asset_terms = _asset_relevance_terms(assets)
    return bool(words.intersection(asset_terms))


def _asset_relevance_terms(assets: Sequence[str]) -> set[str]:
    terms = {
        "forex", "currency", "currencies", "dollar", "euro", "sterling",
        "pound", "yen", "franc", "gold", "silver", "oil", "brent", "wti",
        "gas", "energy", "commodity", "commodities", "nasdaq", "dow", "dax",
        "ftse", "nikkei", "stocks", "equities", "bitcoin", "ethereum", "crypto",
    }
    for asset in assets:
        terms.update(re.findall(r"[a-z0-9]+", asset.casefold()))
    return terms


def _normalize_text(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().casefold())


_MACRO_RELEVANCE_TERMS = (
    "central bank", "federal reserve", "fed ", "ecb", "bank of england",
    "bank of japan", "interest rate", "rate cut", "rate hike", "inflation",
    "consumer price", "cpi", "pce", "employment", "unemployment", "payroll",
    "jobs", "gdp", "gross domestic", "recession", "economic growth",
    "monetary policy", "bond yield", "treasury", "geopolitical", "sanction",
    "war ", "ceasefire", "energy supply", "oil supply", "opec", "inventory",
    "risk-on", "risk-off", "risk appetite", "safe haven", "tariff", "trade war",
)


_UNAVAILABLE = object()
