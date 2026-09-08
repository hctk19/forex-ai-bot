"""Central, persistent and fail-closed gateway for every OpenAI HTTP request."""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .openai_usage import TokenUsage


LOG = logging.getLogger("market_analyst.openai_gateway")


class OpenAIStage(str, Enum):
    NEWS_AI = "NEWS_AI"
    TRADE_AI = "TRADE_AI"
    WEB_RESEARCH = "WEB_RESEARCH"
    LEGACY = "LEGACY"


class OpenAIBudgetBlocked(RuntimeError):
    def __init__(self, stage: OpenAIStage, reason: str) -> None:
        super().__init__(f"OPENAI_BUDGET_BLOCK | stage={stage.value} | reason={reason}")
        self.stage = stage
        self.reason = reason


@dataclass(frozen=True)
class OpenAIBudgetStatus:
    day: str
    calls_used: int
    calls_limit: int
    input_tokens_used: int
    input_tokens_limit: int
    output_tokens_used: int
    output_tokens_limit: int


class OpenAIGateway:
    """Reserve request quota before HTTP and record only SDK-returned usage."""

    def __init__(self, database_path: str | Path) -> None:
        self.database_path = str(database_path)
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        # Legacy deployments commonly carry 2/0 here.  That combination makes
        # NEWS_AI permanently unreachable and leaves too little room for the
        # later web + trade review.  Keep the daily hard cap unchanged, while
        # migrating the per-scan floors required by the three-stage pipeline.
        self.max_calls_per_scan = max(3, _limit("OPENAI_MAX_CALLS_PER_SCAN", 3))
        self.stage_limits = {
            OpenAIStage.NEWS_AI: max(1, _limit("NEWS_AI_MAX_CALLS_PER_SCAN", 1)),
            OpenAIStage.TRADE_AI: _limit("TRADE_AI_MAX_CALLS_PER_SCAN", 1),
            OpenAIStage.WEB_RESEARCH: _limit("WEB_RESEARCH_MAX_CALLS_PER_SCAN", 1),
            OpenAIStage.LEGACY: _limit("LEGACY_MAX_CALLS_PER_SCAN", 1),
        }
        self.max_calls_per_day = _limit("OPENAI_MAX_CALLS_PER_DAY", 30)
        self.budget_timezone = os.getenv("OPENAI_BUDGET_TIMEZONE", "Europe/Istanbul").strip() or "Europe/Istanbul"
        self.max_input_tokens_per_day = _limit("OPENAI_MAX_INPUT_TOKENS_PER_DAY", 100_000)
        self.max_output_tokens_per_day = _limit("OPENAI_MAX_OUTPUT_TOKENS_PER_DAY", 30_000)
        # Keep a protected slice of the daily input budget for the only stages
        # that can turn a deterministic setup into a real signal. NEWS_AI/LEGACY
        # may never consume this reserve. A small final-only overflow lets an
        # already-running deployment recover on the same day after older code
        # has consumed the nominal cap; it cannot be used by news.
        self.final_input_reserve = _limit("OPENAI_FINAL_INPUT_TOKEN_RESERVE", 60_000)
        legacy_overflow_env = os.getenv("OPENAI_FINAL_INPUT_TOKEN_OVERFLOW")
        legacy_final_overflow = _limit("OPENAI_FINAL_INPUT_TOKEN_OVERFLOW", 60_000)
        web_default = legacy_final_overflow if legacy_overflow_env is not None else 90_000
        trade_default = legacy_final_overflow if legacy_overflow_env is not None else 120_000
        self.web_final_input_overflow = _limit("OPENAI_WEB_FINAL_INPUT_OVERFLOW", web_default)
        self.trade_final_input_overflow = _limit("OPENAI_TRADE_FINAL_INPUT_OVERFLOW", trade_default)
        self.trade_final_input_guarantee = _limit("OPENAI_TRADE_FINAL_INPUT_GUARANTEE", 25_000)
        self.instance_id = "unavailable"
        self.scan_id: object = "unavailable"
        self._lock = threading.Lock()
        self._request_seq = 0
        self._scan_calls = 0
        self._stage_calls = {stage: 0 for stage in OpenAIStage}
        self._stage_blocks = {stage: 0 for stage in OpenAIStage}
        self._model_usage: dict[str, dict[str, object]] = {}
        self._initialize()

    def begin_scan(self, instance_id: str, scan_id: object) -> None:
        with self._lock:
            self.instance_id = str(instance_id)
            self.scan_id = scan_id
            self._request_seq = 0
            self._scan_calls = 0
            self._stage_calls = {stage: 0 for stage in OpenAIStage}
            self._stage_blocks = {stage: 0 for stage in OpenAIStage}
            self._model_usage = {}

    def responses_create(
        self, *, stage: OpenAIStage, model: str, operation: str, client,
        request_kwargs: Mapping[str, object],
    ):
        return self._request(
            stage=stage, model=model, operation=operation,
            request=lambda: client.responses.create(**dict(request_kwargs)),
        )

    def chat_completion_create(
        self, *, stage: OpenAIStage, model: str, operation: str, client,
        request_kwargs: Mapping[str, object],
    ):
        return self._request(
            stage=stage, model=model, operation=operation,
            request=lambda: client.chat.completions.create(**dict(request_kwargs)),
        )

    def _request(self, *, stage: OpenAIStage, model: str, operation: str, request):
        request_seq = self._reserve(stage)
        started = time.monotonic()
        LOG.info(
            "OPENAI_REQUEST | instance_id=%s | scan_id=%s | request_seq=%s | "
            "stage=%s | model=%s | operation=%s",
            self.instance_id, self.scan_id, request_seq, stage.value, model, operation,
        )
        response = None
        try:
            response = request()
            usage = _response_usage(response)
            self._record_response(model, usage)
            request_id = _request_id(response)
            LOG.info(
                "OPENAI_RESPONSE | instance_id=%s | scan_id=%s | request_seq=%s | "
                "stage=%s | model=%s | success=true | input_tokens=%s | "
                "cached_input_tokens=%s | output_tokens=%s | request_id=%s | duration_ms=%s",
                self.instance_id, self.scan_id, request_seq, stage.value, model,
                _value(usage.input_tokens), _value(usage.cached_input_tokens),
                _value(usage.output_tokens), request_id,
                round((time.monotonic() - started) * 1000),
            )
            return response
        except Exception as exc:
            self._record_response(model, TokenUsage(None, None, None))
            LOG.info(
                "OPENAI_RESPONSE | instance_id=%s | scan_id=%s | request_seq=%s | "
                "stage=%s | model=%s | success=false | input_tokens=unknown | "
                "cached_input_tokens=unknown | output_tokens=unknown | request_id=%s | duration_ms=%s",
                self.instance_id, self.scan_id, request_seq, stage.value, model,
                _request_id(exc), round((time.monotonic() - started) * 1000),
            )
            raise

    def _reserve(self, stage: OpenAIStage) -> int:
        with self._lock:
            if self._scan_calls >= self.max_calls_per_scan:
                self._block(stage, "SCAN_CALL_LIMIT", self._scan_calls, self.max_calls_per_scan)
            stage_used = self._stage_calls[stage]
            stage_limit = self.stage_limits[stage]
            if stage_used >= stage_limit:
                self._block(stage, "STAGE_CALL_LIMIT", stage_used, stage_limit)
            reason, used, limit = self._reserve_daily(stage)
            if reason is not None:
                self._block(stage, reason, used, limit)
            self._scan_calls += 1
            self._stage_calls[stage] += 1
            self._request_seq += 1
            return self._request_seq

    def _reserve_daily(self, stage: OpenAIStage) -> tuple[str | None, int, int]:
        today = self._budget_day().isoformat()
        with closing(sqlite3.connect(self.database_path, timeout=30)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT calls_used,input_tokens_used,output_tokens_used "
                "FROM openai_request_budget WHERE usage_date=?", (today,),
            ).fetchone()
            calls, input_tokens, output_tokens = (0, 0, 0) if row is None else map(int, row)
            estimated_reserve = _estimated_input_reserve(stage)
            if stage == OpenAIStage.WEB_RESEARCH:
                input_limit = max(0, self.max_input_tokens_per_day + self.web_final_input_overflow - self.trade_final_input_guarantee)
                reserve_reason = "ESTIMATED_FINAL_INPUT_TOKEN_RESERVE"
            elif stage == OpenAIStage.TRADE_AI:
                input_limit = self.max_input_tokens_per_day + self.trade_final_input_overflow
                reserve_reason = "ESTIMATED_FINAL_INPUT_TOKEN_RESERVE"
            else:
                input_limit = max(0, self.max_input_tokens_per_day - self.final_input_reserve)
                reserve_reason = "FINAL_TRADE_INPUT_RESERVE"
            output_limit = self.max_output_tokens_per_day
            output_reserve_reason = "DAILY_OUTPUT_TOKEN_LIMIT"
            if stage == OpenAIStage.WEB_RESEARCH:
                # Web research must never consume the final output budget that
                # the paired Trade AI decision needs.  This is a reservation,
                # not a higher daily cap.
                trade_output_guarantee = _limit(
                    "OPENAI_TRADE_FINAL_OUTPUT_GUARANTEE", 6000,
                )
                output_limit = max(0, output_limit - trade_output_guarantee)
                output_reserve_reason = "FINAL_TRADE_OUTPUT_RESERVE"
            checks = (
                (calls >= self.max_calls_per_day, "DAILY_CALL_LIMIT", calls, self.max_calls_per_day),
                (
                    input_tokens + estimated_reserve > input_limit,
                    reserve_reason,
                    input_tokens + estimated_reserve,
                    input_limit,
                ),
                (input_tokens >= input_limit, "DAILY_INPUT_TOKEN_LIMIT", input_tokens, input_limit),
                (output_tokens >= self.max_output_tokens_per_day, "DAILY_OUTPUT_TOKEN_LIMIT", output_tokens, self.max_output_tokens_per_day),
                (
                    stage == OpenAIStage.WEB_RESEARCH
                    and output_tokens >= output_limit,
                    output_reserve_reason, output_tokens, output_limit,
                ),
            )
            for blocked, reason, used, limit in checks:
                if blocked:
                    connection.rollback()
                    return reason, used, limit
            connection.execute(
                "INSERT INTO openai_request_budget(usage_date,calls_used,input_tokens_used,output_tokens_used) "
                "VALUES(?,1,0,0) ON CONFLICT(usage_date) DO UPDATE SET calls_used=calls_used+1",
                (today,),
            )
            connection.commit()
        return None, 0, 0

    def _record_response(self, model: str, usage: TokenUsage) -> None:
        complete = usage.input_tokens is not None and usage.output_tokens is not None
        if complete:
            with closing(sqlite3.connect(self.database_path, timeout=30)) as connection, connection:
                connection.execute(
                    "UPDATE openai_request_budget SET input_tokens_used=input_tokens_used+?, "
                    "output_tokens_used=output_tokens_used+? WHERE usage_date=?",
                    (int(usage.input_tokens or 0), int(usage.output_tokens or 0), self._budget_day().isoformat()),
                )
        with self._lock:
            model_state = self._model_usage.setdefault(model, {
                "calls": 0, "input_tokens": 0, "cached_input_tokens": 0,
                "output_tokens": 0, "complete": True,
            })
            model_state["calls"] = int(model_state["calls"]) + 1
            if not complete or usage.cached_input_tokens is None:
                model_state["complete"] = False
            else:
                model_state["input_tokens"] = int(model_state["input_tokens"]) + int(usage.input_tokens or 0)
                model_state["cached_input_tokens"] = int(model_state["cached_input_tokens"]) + int(usage.cached_input_tokens or 0)
                model_state["output_tokens"] = int(model_state["output_tokens"]) + int(usage.output_tokens or 0)

    def _budget_day(self, now: datetime | None = None) -> date:
        """Return the configured local calendar day for daily OpenAI budgets.

        Render commonly runs in UTC, while the trading operation is based in
        Europe/Istanbul.  Persisted rows are keyed by this explicit trading-day
        date so a process restart cannot carry yesterday's quota into today.
        """
        current = now or datetime.now(UTC)
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        try:
            zone = ZoneInfo(self.budget_timezone)
        except ZoneInfoNotFoundError:
            LOG.warning(
                "OPENAI_BUDGET_TIMEZONE_INVALID | configured=%s | fallback=UTC",
                self.budget_timezone,
            )
            zone = UTC
        return current.astimezone(zone).date()

    def _block(self, stage: OpenAIStage, reason: str, used: int, limit: int) -> None:
        self._stage_blocks[stage] += 1
        LOG.warning(
            "OPENAI_BUDGET_BLOCK | instance_id=%s | scan_id=%s | stage=%s | "
            "reason=%s | used=%s | limit=%s",
            self.instance_id, self.scan_id, stage.value, reason, used, limit,
        )
        raise OpenAIBudgetBlocked(stage, reason)

    def stage_calls(self, stage: OpenAIStage) -> int:
        return self._stage_calls[stage]

    def stage_blocks(self, stage: OpenAIStage) -> int:
        """Return fail-closed budget blocks without counting HTTP requests."""
        return self._stage_blocks[stage]

    def scan_calls(self) -> int:
        return self._scan_calls

    def model_usage(self) -> Mapping[str, Mapping[str, object]]:
        result = {}
        for model, values in self._model_usage.items():
            complete = bool(values["complete"])
            result[model] = {
                "calls": int(values["calls"]),
                "input_tokens": int(values["input_tokens"]) if complete else None,
                "cached_input_tokens": int(values["cached_input_tokens"]) if complete else None,
                "output_tokens": int(values["output_tokens"]) if complete else None,
            }
        return result

    def budget_status(self, day: date | None = None) -> OpenAIBudgetStatus:
        day = day or self._budget_day()
        with closing(sqlite3.connect(self.database_path)) as connection:
            row = connection.execute(
                "SELECT calls_used,input_tokens_used,output_tokens_used "
                "FROM openai_request_budget WHERE usage_date=?", (day.isoformat(),),
            ).fetchone()
        calls, input_tokens, output_tokens = (0, 0, 0) if row is None else map(int, row)
        return OpenAIBudgetStatus(
            day.isoformat(), calls, self.max_calls_per_day,
            input_tokens, self.max_input_tokens_per_day,
            output_tokens, self.max_output_tokens_per_day,
        )

    def _initialize(self) -> None:
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS openai_request_budget ("
                "usage_date TEXT PRIMARY KEY,calls_used INTEGER NOT NULL," 
                "input_tokens_used INTEGER NOT NULL,output_tokens_used INTEGER NOT NULL)"
            )


def _response_usage(response: object) -> TokenUsage:
    usage = _field(response, "usage")
    input_tokens = _integer(_field(usage, "input_tokens"))
    output_tokens = _integer(_field(usage, "output_tokens"))
    details = _field(usage, "input_tokens_details")
    cached = _integer(_field(details, "cached_tokens"))
    if cached is None:
        cached = _integer(_field(details, "cache_read_tokens"))
    return TokenUsage(input_tokens, cached, output_tokens)


def _request_id(value: object) -> str:
    for name in ("_request_id", "request_id"):
        candidate = _field(value, name)
        if candidate:
            return str(candidate)
    return "unknown"


def _field(value: object, name: str):
    if value is None:
        return None
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _integer(value: object) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _limit(name: str, default: int) -> int:
    try:
        return max(0, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def _value(value: int | None) -> str:
    return "unknown" if value is None else str(value)


def _estimated_input_reserve(stage: OpenAIStage) -> int:
    mapping = {
        OpenAIStage.NEWS_AI: ("OPENAI_NEWS_ESTIMATED_INPUT_RESERVE", 5000),
        OpenAIStage.WEB_RESEARCH: ("OPENAI_WEB_ESTIMATED_INPUT_RESERVE", 45000),
        OpenAIStage.TRADE_AI: ("OPENAI_TRADE_ESTIMATED_INPUT_RESERVE", 15000),
        OpenAIStage.LEGACY: ("OPENAI_LEGACY_ESTIMATED_INPUT_RESERVE", 5000),
    }
    name, default = mapping[stage]
    return _limit(name, default)
