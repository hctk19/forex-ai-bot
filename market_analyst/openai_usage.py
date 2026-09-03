"""Exact Responses API token telemetry with persistent daily counters."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Iterator, Mapping, Sequence


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None


class TokenUsageAccumulator:
    """Accumulate only usage values returned by the API response."""

    def __init__(self) -> None:
        self._input_tokens = 0
        self._cached_input_tokens = 0
        self._output_tokens = 0
        self._responses_without_usage = 0

    def checkpoint(self) -> tuple[int, int, int, int]:
        return (
            self._input_tokens,
            self._cached_input_tokens,
            self._output_tokens,
            self._responses_without_usage,
        )

    def record(self, response: object) -> None:
        usage = _field(response, "usage")
        input_tokens = _integer(_field(usage, "input_tokens"))
        output_tokens = _integer(_field(usage, "output_tokens"))
        if usage is None or input_tokens is None or output_tokens is None:
            self._responses_without_usage += 1
            return
        details = _field(usage, "input_tokens_details")
        cached = _integer(_field(details, "cached_tokens"))
        if cached is None:
            cached = _integer(_field(details, "cache_read_tokens"))
        self._input_tokens += input_tokens
        self._cached_input_tokens += cached or 0
        self._output_tokens += output_tokens

    def since(
        self, checkpoint: tuple[int, int, int, int] | None, *, api_calls: int,
    ) -> TokenUsage:
        if api_calls == 0:
            return TokenUsage(0, 0, 0)
        if checkpoint is None:
            return TokenUsage(None, None, None)
        input_before, cached_before, output_before, missing_before = checkpoint
        if self._responses_without_usage > missing_before:
            return TokenUsage(None, None, None)
        return TokenUsage(
            self._input_tokens - input_before,
            self._cached_input_tokens - cached_before,
            self._output_tokens - output_before,
        )

    def totals(self, *, api_calls: int) -> TokenUsage:
        return self.since((0, 0, 0, 0), api_calls=api_calls)


@dataclass(frozen=True)
class DailyOpenAIUsage:
    day: str
    news_calls: int
    trade_ai_calls: int
    web_research_calls: int
    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None


class OpenAIUsageStore:
    """Store rolling daily call/token totals in durable PostgreSQL when available.

    Render process restarts must not reset the daily OpenAI budget.  DATABASE_URL
    is therefore preferred (the project already uses it for persistent candle
    storage); SQLite remains a controlled fallback for local/dev deployments.
    """

    def __init__(
        self, database_path: str | Path, *, database_url: str | None = None,
    ) -> None:
        self.database_path = str(database_path)
        self.database_url = (
            os.getenv("DATABASE_URL", "").strip()
            if database_url is None else database_url.strip()
        )
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        self.backend = "sqlite"
        self._initialize()

    @property
    def persistent(self) -> bool:
        if self.backend == "postgres":
            return True
        return (
            os.getenv("V2_PERSISTENT_STORAGE", "false").lower() == "true"
            and Path(self.database_path).parent.resolve()
            == Path(os.getenv("V2_STATE_DIR", ".")).expanduser().resolve()
        )

    def record(
        self,
        day: date,
        *,
        news_calls: int,
        trade_ai_calls: int,
        web_research_calls: int,
        usage: TokenUsage,
    ) -> DailyOpenAIUsage:
        complete = all(
            value is not None
            for value in (
                usage.input_tokens,
                usage.cached_input_tokens,
                usage.output_tokens,
            )
        )
        values = (
            day.isoformat(), int(news_calls), int(trade_ai_calls),
            int(web_research_calls), int(usage.input_tokens or 0),
            int(usage.cached_input_tokens or 0), int(usage.output_tokens or 0),
            bool(complete) if self.backend == "postgres" else int(complete),
        )
        with self._connection() as connection:
            self._execute(
                connection,
                """INSERT INTO openai_usage_daily
                (usage_date,news_calls,trade_ai_calls,web_research_calls,
                 input_tokens,cached_input_tokens,output_tokens,token_usage_complete)
                VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(usage_date) DO UPDATE SET
                news_calls=openai_usage_daily.news_calls+excluded.news_calls,
                trade_ai_calls=openai_usage_daily.trade_ai_calls+excluded.trade_ai_calls,
                web_research_calls=openai_usage_daily.web_research_calls+excluded.web_research_calls,
                input_tokens=openai_usage_daily.input_tokens+excluded.input_tokens,
                cached_input_tokens=openai_usage_daily.cached_input_tokens+excluded.cached_input_tokens,
                output_tokens=openai_usage_daily.output_tokens+excluded.output_tokens,
                token_usage_complete=openai_usage_daily.token_usage_complete AND excluded.token_usage_complete""",
                values,
            )
            connection.commit()
        return self.read(day)

    def read(self, day: date) -> DailyOpenAIUsage:
        with self._connection() as connection:
            row = self._execute(
                connection,
                """SELECT usage_date,news_calls,trade_ai_calls,web_research_calls,
                input_tokens,cached_input_tokens,output_tokens,token_usage_complete
                FROM openai_usage_daily WHERE usage_date=?""",
                (day.isoformat(),),
            ).fetchone()
        if row is None:
            return DailyOpenAIUsage(day.isoformat(), 0, 0, 0, 0, 0, 0)
        complete = bool(row[7])
        return DailyOpenAIUsage(
            str(row[0]), int(row[1]), int(row[2]), int(row[3]),
            int(row[4]) if complete else None,
            int(row[5]) if complete else None,
            int(row[6]) if complete else None,
        )

    def _initialize(self) -> None:
        if self.database_url:
            try:
                with self._postgres_connection() as connection:
                    self._create_schema(connection, postgres=True)
                    connection.commit()
                self.backend = "postgres"
                return
            except Exception:
                # Budget tracking must never crash the trading loop.  Fall back
                # to SQLite; startup diagnostics will still report non-persistent
                # state when no Render disk is mounted.
                self.backend = "sqlite"
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection:
            self._create_schema(connection, postgres=False)
            connection.commit()

    @contextmanager
    def _connection(self) -> Iterator[object]:
        if self.backend == "postgres":
            with self._postgres_connection() as connection:
                yield connection
            return
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection:
            yield connection

    @contextmanager
    def _postgres_connection(self) -> Iterator[object]:
        import psycopg
        connection = psycopg.connect(self.database_url, connect_timeout=5)
        try:
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _execute(connection, sql: str, params: Sequence[object] = ()):
        module = type(connection).__module__.split(".", 1)[0]
        statement = sql.replace("?", "%s") if module == "psycopg" else sql
        return connection.execute(statement, params)

    @staticmethod
    def _create_schema(connection, *, postgres: bool) -> None:
        boolean_type = "BOOLEAN" if postgres else "INTEGER"
        connection.execute(
            f"""CREATE TABLE IF NOT EXISTS openai_usage_daily (
            usage_date TEXT PRIMARY KEY,
            news_calls INTEGER NOT NULL,
            trade_ai_calls INTEGER NOT NULL,
            web_research_calls INTEGER NOT NULL,
            input_tokens INTEGER NOT NULL,
            cached_input_tokens INTEGER NOT NULL,
            output_tokens INTEGER NOT NULL,
            token_usage_complete {boolean_type} NOT NULL)"""
        )


def combine_usage(parts: tuple[TokenUsage, ...]) -> TokenUsage:
    fields = ("input_tokens", "cached_input_tokens", "output_tokens")
    totals: dict[str, int | None] = {}
    for field in fields:
        values = tuple(getattr(part, field) for part in parts)
        totals[field] = None if any(value is None for value in values) else sum(values)
    return TokenUsage(**totals)


def token_usage_from_metrics(metrics: Mapping[str, object], *, calls: int) -> TokenUsage:
    if calls == 0:
        return TokenUsage(0, 0, 0)
    return TokenUsage(
        _integer(metrics.get("input_tokens")),
        _integer(metrics.get("cached_input_tokens")),
        _integer(metrics.get("output_tokens")),
    )


def log_token_value(value: int | None) -> str:
    return "unknown" if value is None else str(value)


def _field(value: object, name: str):
    if value is None:
        return None
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _integer(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None
