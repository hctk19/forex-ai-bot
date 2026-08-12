"""Persistent, scan-global semantic interpretation cache for news articles."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .news_macro import AssetImpact, Direction, SemanticAssessment, SemanticInterpreter, SourceArticle


@dataclass(frozen=True)
class SemanticNewsMetrics:
    articles: int
    unique_articles: int
    cache_hits: int
    openai_calls: int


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
        configured = bool(self.interpreter and getattr(self.interpreter, "api_key", ""))
        for identifier, article in unique.items():
            cached = self._read(identifier, article)
            if cached is not None:
                cache_hits += 1
                if cached is not _UNAVAILABLE:
                    assessments.append(cached)
                continue
            if not configured:
                continue
            openai_calls += 1
            try:
                assessment = self.interpreter.assess(article, self.assets)
            except Exception:
                assessment = None
            self._write(identifier, article, assessment)
            if assessment is not None:
                assessments.append(assessment)
        return SemanticNewsBatch(
            tuple(assessments),
            SemanticNewsMetrics(len(articles), len(unique), cache_hits, openai_calls),
        )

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
    if canonical:
        identity = f"url:{canonical}"
    else:
        identity = "article:" + "|".join((
            article.headline.strip().casefold(), article.source.strip().casefold(),
            article.published_at.astimezone(UTC).isoformat(),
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


_UNAVAILABLE = object()
