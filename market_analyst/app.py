"""Runnable V2 scanner with the complete production analysis path."""

from __future__ import annotations

import json
import itertools
import logging
import os
import shutil
import sqlite3
import threading
import time
import uuid
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from .analyst import analyze_market
from .assets import list_asset_profiles
from .context import CalendarEvent, MacroFactor, NewsItem, Sentiment
from .cooldown import PersistentCooldown
from .decision import assess_trend_path_directions
from .market_data import (
    FreshnessEvaluation, MarketDataUnavailable, evaluate_freshness,
)
from .memory import AnalysisMemory
from .models import (
    AnalysisReason, Decision, MarketRegime, SetupQuality, Timeframe, TradeAIVerdict,
    TradeIdea, TradePlanValidation, TradeTarget, TradeWebBias,
    TradeWebResearchStatus, WaitSeverity,
)
from .multi_timeframe import TrendDirection
from .news_macro import (
    Direction, FinancialModelingPrepCalendarSource, IntradayMarketState, MacroObservation,
    NewsFetchMetrics, NewsHealthState, NewsMacroContext, NewsMacroIntelligence, NewsSourceBatch,
    OpenAISemanticInterpreter, RssNewsSource, SourceArticle, configured_news_feeds,
)
from .reporting import render_telegram_analysis
from .provider_router import (
    HybridMarketDataProvider, IG_COMMODITY_ASSETS, IG_INDEX_INTRADAY_ASSETS,
)
from .runner import DEEP_REFRESH_SECONDS, analysis_history_limit, build_provider_snapshot
from .semantic_news_cache import PersistentSemanticNewsCache
from .openai_usage import (
    OpenAIUsageStore, combine_usage, log_token_value, token_usage_from_metrics,
)
from .openai_gateway import OpenAIGateway, OpenAIStage
from .contextual_evidence import assess_session
from .trade_ai import OpenAITradeReviewer
from .web_research import OpenAITradeWebResearcher
from .execution_distance import EXECUTION_DISTANCE_CODE, instrument_distance_unit
from .signal_safety import assess_live_execution, assess_signal_safety

LOG = logging.getLogger("market_analyst")
_DEFAULT_INTERPRETER = object()
_DEFAULT_TRADE_REVIEWER = object()
_DEFAULT_WEB_RESEARCHER = object()
_CANDIDATE_BLOCKERS = (
    "NO_DIRECTION", "TREND_ALIGNMENT", "QUALITY_THRESHOLD", "SESSION_GATE",
    "FRESHNESS_GATE", "STRUCTURE_GATE", "VOLATILITY_GATE", "CHASE_GATE",
    "TRADE_PLAN", "STOP_VALIDATION", "TARGET_VALIDATION", "MIN_RR",
    "EXECUTION_GATE", "PRICE_ACTION_CONTRADICTION",
    "CORRELATION_CONTRADICTION", "MANIPULATION_REGIME",
    "CONFIRMATION_MISSING", "CONFIRMATION_DATA_UNAVAILABLE", "REGIME_GATE",
    "MACRO_NEWS_CONFLICT", "EXECUTION_DISTANCE", "SAFETY_GUARD", "OTHER",
)
_FUNNEL_GATE_FIELDS = (
    "volatility", "execution", "trend", "structure", "price_action",
    "correlation", "stop", "targets", "min_rr", "execution_distance",
    "quality",
)
_FUNNEL_GATE_STATES = {"PASS", "BLOCK", "NOT_EVALUATED"}
_PERSISTENCE_STATUS_LOGGED: set[str] = set()
_RUNTIME_INSTANCE_ID = uuid.uuid4().hex[:12]
_RUNTIME_STARTED_AT = datetime.now(UTC)
_RUNTIME_LOGGED = False
_RUNTIME_LOG_LOCK = threading.Lock()
_SCAN_SINGLE_FLIGHT = threading.Lock()
_SCAN_IDS = itertools.count(1)
_TELEGRAM_DELIVERY_META: dict[str, object] = {
    "http_status": None, "error_type": "UNAVAILABLE",
    "chunks_total": 0, "chunks_sent": 0, "partial_delivery": False,
}
_PERSISTENT_STATE_FILES = (
    "market_analyst.db", "market_analyst.db-wal", "market_analyst.db-shm",
    "sent_trade_journal.csv", "commodity_candles.sqlite3",
    "ig_market_data.sqlite3", "yfinance_cache.sqlite3",
    "twelvedata_cache.sqlite3",
)


def main() -> None:
    defaults = {"FINAL_AI_APPROVAL_ENABLED": "false", "NEWS_AI_ENABLED": "false",
                "V3_REFERENCE_DEMO_ENABLED": "true", "V3_FAMILY_STRATEGIES_ENABLED": "true"}
    previous = {key: os.environ.get(key) for key in defaults}
    for key, value in defaults.items():
        os.environ.setdefault(key, value)
    try:
        _main_impl()
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)


from .quiet_hours import quiet_seconds


def _wait_for_session(once):
    while (delay := quiet_seconds(datetime.now(UTC))) > 0:
        if once:
            return False
        _sleep("ISTANBUL_QUIET_HOURS", delay)
    return True


def _main_impl() -> None:
    _configure_logging()
    _configure_default_state_dir()
    from .storage_maintenance import maintain_storage
    maintain_storage(_state_database_path().parent, startup=True)
    _log_runtime_instance()
    interval = int(os.getenv("SCAN_INTERVAL_SEC", "300"))
    once = os.getenv("RUN_ONCE", "false").lower() == "true"
    _log_telegram_status()
    _log_ai_status()
    provider = HybridMarketDataProvider()
    # This exact instance is initialized once, then reused by every scan.
    # Keeping construction and startup adjacent makes the production
    # ``python main.py`` wiring explicit and prevents an unused provider from
    # being authenticated while another instance performs the scan.
    from .telegram_status import StatusCommandService
    status_commands = StatusCommandService(_state_database_path())
    if not once:
        status_commands.start()
    try:
        if not _wait_for_session(once):
            return
        provider.startup()
        while _wait_for_session(once):
            cycle_started = time.monotonic()
            maintain_storage(_state_database_path().parent)
            try:
                scan_once(provider=provider)
            except sqlite3.OperationalError as exc:
                if not any(word in str(exc).lower() for word in ('disk is full', 'database is locked', 'database table is locked')):
                    raise
                LOG.error('SCAN_STORAGE_UNAVAILABLE | error_type=%s | action=RECOVER_AND_RETRY | trade_admission=BLOCKED', type(exc).__name__)
                maintain_storage(_state_database_path().parent, force=True)
                if once:
                    raise
            elapsed = time.monotonic() - cycle_started
            if once:
                return
            wait_seconds = _scheduled_scan_wait(interval, elapsed, datetime.now(UTC))
            LOG.info("NEXT_SCAN | wait_seconds=%.2f | cadence_seconds=%s", wait_seconds, interval)
            _sleep("SCAN_INTERVAL", wait_seconds)
    finally:
        status_commands.stop()
        if hasattr(provider, "shutdown"):
            provider.shutdown()


def _state_database_path() -> Path:
    """Resolve SQLite independently of the process working directory."""
    project_root = Path(__file__).resolve().parent.parent
    configured = os.getenv("V2_STATE_DIR", "").strip()
    state_dir = Path(configured).expanduser() if configured else project_root
    if not state_dir.is_absolute():
        state_dir = project_root / state_dir
    return state_dir.resolve() / "market_analyst.db"


def _configure_default_state_dir() -> None:
    """Use Render's conventional persistent mount when it is available."""
    project_root = Path(__file__).resolve().parent.parent
    configured = os.getenv("V2_STATE_DIR", "").strip()
    if configured:
        configured_path = Path(configured).expanduser()
        if not configured_path.is_absolute():
            configured_path = project_root / configured_path
        persistent_requested = (
            os.getenv("V2_PERSISTENT_STORAGE", "false").lower() == "true"
        )
        if persistent_requested and not configured_path.exists():
            os.environ["V2_STATE_DIR"] = str(project_root)
            os.environ["V2_PERSISTENT_STORAGE"] = "false"
            LOG.warning(
                "PERSISTENT_STATE_MOUNT_MISSING | configured=%s | "
                "fallback=%s | action=ATTACH_RENDER_DISK",
                configured_path, project_root,
            )
            return
        configured_path.mkdir(parents=True, exist_ok=True)
        os.environ["V2_STATE_DIR"] = str(configured_path.resolve())
        if persistent_requested:
            LOG.info(
                "PERSISTENT_STATE_CONFIGURED | state_dir=%s | source=ENVIRONMENT",
                configured_path.resolve(),
            )
        return
    render_disk = Path("/var/data")
    if render_disk.is_dir() and os.access(render_disk, os.W_OK):
        migrated = _migrate_existing_state(project_root, render_disk)
        os.environ["V2_STATE_DIR"] = str(render_disk)
        os.environ["V2_PERSISTENT_STORAGE"] = "true"
        LOG.info(
            "PERSISTENT_STATE_AUTO_CONFIGURED | state_dir=%s | source=RENDER_DISK | "
            "migrated_files=%s",
            render_disk, migrated,
        )
    else:
        os.environ["V2_PERSISTENT_STORAGE"] = "false"
        LOG.warning(
            "PERSISTENT_STATE_UNAVAILABLE | state_dir=%s | action=SET_V2_STATE_DIR_TO_PERSISTENT_DISK",
            render_disk,
        )


def _migrate_existing_state(source_dir: Path, destination_dir: Path) -> int:
    """Copy pre-mount state once, without overwriting newer disk history."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    migrated = 0
    for name in _PERSISTENT_STATE_FILES:
        source = source_dir / name
        destination = destination_dir / name
        if not source.is_file() or destination.exists():
            continue
        try:
            shutil.copy2(source, destination)
            migrated += 1
        except OSError as exc:
            LOG.warning(
                "PERSISTENT_STATE_MIGRATION_FAILED | file=%s | error_type=%s",
                name, type(exc).__name__,
            )
    return migrated


def _log_persistence_status(memory: AnalysisMemory, database_path: Path) -> None:
    resolved = str(database_path.resolve())
    if resolved in _PERSISTENCE_STATUS_LOGGED:
        return
    _PERSISTENCE_STATUS_LOGGED.add(resolved)
    counts = memory.persistence_counts()
    persistent = os.getenv("V2_PERSISTENT_STORAGE", "false").lower() == "true"
    LOG.info(
        "PERSISTENCE_STATUS | db_path=%s | signals_count=%s | realized_count=%s | persistent=%s",
        resolved, counts["signals_count"], counts["realized_count"],
        str(persistent).lower(),
    )


def _empty_scan_counts() -> dict[str, int]:
    return {
        "BUY": 0, "SELL": 0, "WAIT": 0, "NO_TRADE": 0,
        "DATA_UNAVAILABLE": 0, "COLD": 0, "COOLDOWN": 0, "ERROR": 0,
        "AI_REJECTED": 0, "AI_NO_OPINION": 0, "AI_REVIEW_UNAVAILABLE": 0,
        "WEB_RESEARCH_UNAVAILABLE": 0, "AI_REVIEW_BUDGET_NOT_SELECTED": 0,
        "SETUP_WATCH": 0, "LIVE_EXECUTION_BLOCKED": 0,
        "LOSS_STREAK_BLOCKED": 0, "CAPITAL_PROTECTION_BLOCKED": 0,
    }


def _log_runtime_instance() -> None:
    global _RUNTIME_LOGGED
    with _RUNTIME_LOG_LOCK:
        if _RUNTIME_LOGGED:
            return
        _RUNTIME_LOGGED = True
        LOG.info(
            "RUNTIME_INSTANCE | instance_id=%s | pid=%s | started_at=%s",
            _RUNTIME_INSTANCE_ID, os.getpid(), _RUNTIME_STARTED_AT.isoformat(),
        )


def scan_once(
    *, provider=None, articles=None, calendar=None, observations=None,
    semantic_interpreter=_DEFAULT_INTERPRETER, semantic_cache_path=None,
    trade_reviewer=_DEFAULT_TRADE_REVIEWER,
    web_researcher=_DEFAULT_WEB_RESEARCHER,
) -> dict[str, int]:
    """Run one single-flight production scan with process-stable telemetry."""
    _log_runtime_instance()
    scan_id = next(_SCAN_IDS)
    if not _SCAN_SINGLE_FLIGHT.acquire(blocking=False):
        LOG.warning(
            "SCAN_SKIPPED | instance_id=%s | scan_id=%s | reason=PREVIOUS_SCAN_STILL_RUNNING",
            _RUNTIME_INSTANCE_ID, scan_id,
        )
        return _empty_scan_counts()
    started = time.monotonic()
    completed = False
    LOG.info("SCAN_START | instance_id=%s | scan_id=%s", _RUNTIME_INSTANCE_ID, scan_id)
    try:
        result = _scan_once_impl(
            provider=provider, articles=articles, calendar=calendar,
            observations=observations, semantic_interpreter=semantic_interpreter,
            semantic_cache_path=semantic_cache_path, trade_reviewer=trade_reviewer,
            web_researcher=web_researcher, _instance_id=_RUNTIME_INSTANCE_ID,
            _scan_id=scan_id,
        )
        completed = True
        return result
    finally:
        LOG.info(
            ("SCAN_COMPLETE" if completed else "SCAN_FAILED") + " | instance_id=%s | scan_id=%s | duration_seconds=%.2f",
            _RUNTIME_INSTANCE_ID, scan_id, time.monotonic() - started,
        )
        _SCAN_SINGLE_FLIGHT.release()


def _scan_once_impl(
    *, provider=None, articles=None, calendar=None, observations=None,
    semantic_interpreter=_DEFAULT_INTERPRETER, semantic_cache_path=None,
    trade_reviewer=_DEFAULT_TRADE_REVIEWER,
    web_researcher=_DEFAULT_WEB_RESEARCHER,
    _instance_id: str, _scan_id: int,
) -> dict[str, int]:
    """Run provider -> technical -> semantic news/macro -> decision -> delivery."""
    full_scan_started = time.monotonic()
    provider = provider or HybridMarketDataProvider()
    if hasattr(provider, "reset_scan_metrics"):
        provider.reset_scan_metrics()
    if hasattr(provider, "begin_scan"):
        provider.begin_scan(_scan_id)
    profiles = tuple(list_asset_profiles())
    scan_started_at = datetime.now(UTC)
    if isinstance(provider, HybridMarketDataProvider):
        refresh_policies = {profile.symbol: _refresh_policy(profile, provider, scan_started_at) for profile in profiles}
        provider.prepare_scan(refresh_policies)
    initial_expected_m5 = _m5_expected_boundary(datetime.now(UTC))
    news_macro_started = time.monotonic()
    calendar_batch = calendar if calendar is not None else _calendar_events()
    calendar = tuple(calendar_batch)
    instrument_mode=os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED","false").lower()=="true"
    specialty_batch=None
    if articles is None and instrument_mode:
        from .specialty_feeds import collect
        specialty_batch=collect(scan_started_at,_state_database_path())
        articles=tuple(specialty_batch.articles)
        succeeded=sum(h.get("available") is True for h in specialty_batch.health.values())
        news_batch=NewsSourceBatch(articles,
            NewsHealthState.CURRENT_NEWS_FOUND if articles else
            NewsHealthState.NO_RELEVANT_NEWS if succeeded else NewsHealthState.SOURCES_UNAVAILABLE,
            NewsFetchMetrics(articles_fetched=len(articles),articles_fresh=len(articles),
                sources_total=len(specialty_batch.feeds),sources_succeeded=succeeded,
                sources_failed=len(specialty_batch.feeds)-succeeded))
    elif articles is None:
        news_batch = _source_articles_with_health(scan_started_at)
        articles = tuple(news_batch.articles)
    else:
        articles = tuple(articles)
        news_batch = NewsSourceBatch(
            articles,
            NewsHealthState.CURRENT_NEWS_FOUND if articles else NewsHealthState.NO_RELEVANT_NEWS,
            NewsFetchMetrics(
                articles_fetched=len(articles), articles_fresh=len(articles),
                sources_total=1, sources_succeeded=1,
            ),
        )
    observations = tuple(observations) if observations is not None else _macro_observations(provider)
    intelligence = NewsMacroIntelligence()
    database_path = _state_database_path()
    state_dir = database_path.parent
    state_dir.mkdir(parents=True, exist_ok=True)
    memory = AnalysisMemory(database_path)
    paper_journal = None
    if os.getenv('V3_SHADOW_AGENTS_ENABLED', 'true').lower() == 'true':
        try:
            from .agents.runtime import PaperJournal
            paper_journal = PaperJournal(database_path)
            LOG.info('V3_POSITION_NOTEBOOK | path=%s', paper_journal.export_notebook())
            LOG.info('V3_RUNTIME | mode=PAPER_ONLY | risk_snapshot_configured=%s',
                     bool(os.getenv('V3_RISK_SNAPSHOT_PATH', '').strip()))
        except Exception:
            LOG.exception('V3_PAPER_JOURNAL_UNAVAILABLE')
    _refresh_sent_trade_journal(memory)
    _log_persistence_status(memory, database_path)
    openai_gateway = OpenAIGateway(database_path)
    openai_gateway.begin_scan(_instance_id, _scan_id)
    cooldown = PersistentCooldown(database_path, int(os.getenv("SYMBOL_SIGNAL_COOLDOWN_MINUTES", "180")))
    counts = _empty_scan_counts()
    quality_counts = {"A+": 0, "A": 0, "B": 0}
    candidate_blockers = {name: 0 for name in _CANDIDATE_BLOCKERS}
    unavailable_causes: dict[str, str] = {}
    explicit_ai_component = any(item is not marker for item, marker in (
        (semantic_interpreter, _DEFAULT_INTERPRETER),
        (trade_reviewer, _DEFAULT_TRADE_REVIEWER),
        (web_researcher, _DEFAULT_WEB_RESEARCHER),
    ))
    openai_enabled = (
        os.getenv("OPENAI_FEATURES_ENABLED", "false").strip().lower() == "true"
        or explicit_ai_component
    )
    interpreter = (
        OpenAISemanticInterpreter(gateway=openai_gateway)
        if semantic_interpreter is _DEFAULT_INTERPRETER and openai_enabled
        and os.getenv("NEWS_AI_ENABLED", "true").strip().lower() == "true"
        else None if semantic_interpreter is _DEFAULT_INTERPRETER else semantic_interpreter
    )
    final_ai_enabled = os.getenv("FINAL_AI_APPROVAL_ENABLED", "true").strip().lower() == "true"
    reviewer = (
        OpenAITradeReviewer(database_path, gateway=openai_gateway)
        if trade_reviewer is _DEFAULT_TRADE_REVIEWER and openai_enabled and final_ai_enabled
        else None if trade_reviewer is _DEFAULT_TRADE_REVIEWER else trade_reviewer
    )
    researcher = (
        OpenAITradeWebResearcher(database_path, gateway=openai_gateway)
        if openai_enabled and final_ai_enabled and web_researcher is _DEFAULT_WEB_RESEARCHER and trade_reviewer is _DEFAULT_TRADE_REVIEWER
        else None if web_researcher is _DEFAULT_WEB_RESEARCHER else web_researcher
    )
    capital_protection = os.getenv("CAPITAL_PROTECTION_MODE", "false").lower() == "true"
    ai_required = capital_protection or (
        openai_enabled and os.getenv("AI_TRADE_REVIEW_REQUIRED", "true").lower() == "true"
    )
    web_required = capital_protection or (
        openai_enabled and os.getenv("AI_WEB_RESEARCH_REQUIRED", "true").lower() == "true"
    )
    LOG.info(
        "OPENAI_RUNTIME_MODE | enabled=%s | mode=%s | default_components=%s",
        str(openai_enabled).lower(),
        "OPENAI_REVIEW" if openai_enabled else "DETERMINISTIC_STRICT",
        str(not explicit_ai_component).lower(),
    )
    strict_safety_required = (
        isinstance(provider, HybridMarketDataProvider)
        or os.getenv("STRICT_SIGNAL_SAFETY_REQUIRED", "false").lower() == "true"
    )
    global_assets = tuple(profile.symbol for profile in profiles) + ("DXY", "US10Y", "VIX")
    semantic_batch = PersistentSemanticNewsCache(
        semantic_cache_path or database_path, interpreter, global_assets,
    ).interpret(articles)
    LOG.info("SCAN_STAGE | stage=news_macro | seconds=%.4f", time.monotonic() - news_macro_started)
    _pre_analysis_m5_check(
        provider, tuple(profile.symbol for profile in profiles),
        initial_expected_m5, datetime.now(UTC),
        instance_id=_instance_id, scan_id=_scan_id,
    )
    twelvedata_seconds = 0.0
    analysis_seconds = 0.0
    pending_analyses: list[dict[str, object]] = []
    group_refresh_attempts = {}
    from .market_groups import refresh_scan_order
    from .scarcity import enabled as scarcity_enabled, repair_streaks
    if not final_ai_enabled and paper_journal is not None and scarcity_enabled():
        priority = repair_streaks(provider, scan_started_at)
        scan_profiles = refresh_scan_order(profiles, scan_started_at, repair_priority=priority)
        LOG.info("PAPER_REPAIR_PRIORITY | %s", json.dumps(dict(
            eligible_miss_streaks=priority,
            first_symbols=[p.symbol for p in scan_profiles[:8]]), allow_nan=False))
    else:
        scan_profiles = profiles if final_ai_enabled else refresh_scan_order(profiles, scan_started_at)
    if paper_journal is not None and not final_ai_enabled:
        from .paper_quotes import prepare_quotes
        prepare_quotes(provider,tuple(profile.symbol for profile in profiles))
    for profile in scan_profiles:
        data_started = time.monotonic()
        data_finished = False
        analysis_started = None
        try:
            now = datetime.now(UTC)
            refresh_seconds = _refresh_policy(profile, provider, now)
            snapshot = build_provider_snapshot(
                profile.symbol, provider, timeframes=getattr(profile, "preferred_timeframes", tuple(DEEP_REFRESH_SECONDS["WARM"])),
                refresh_seconds=refresh_seconds,
            )
            group_repair = {}
            if not final_ai_enabled:
                from .market_groups import repair_reference_snapshot
                snapshot, group_repair = repair_reference_snapshot(
                    profile, provider, snapshot, now, group_refresh_attempts)
                if group_repair.get('status') not in {'NOT_NEEDED','REFRESH_NOT_AVAILABLE'}:
                    LOG.info('V3_GROUP_DATA_REPAIR | symbol=%s | %s', profile.symbol, json.dumps(group_repair))
            data_elapsed = time.monotonic() - data_started
            data_finished = True
            if hasattr(provider, "provider_name") and provider.provider_name(profile.symbol) == "twelvedata":
                twelvedata_seconds += data_elapsed
            analysis_started = time.monotonic()
            _update_pending_signals(memory, profile.symbol, snapshot, now)
            if paper_journal is not None and Timeframe.M5 in snapshot.series:
                try:
                    from .paper_costs import capture_quote
                    paper_journal.record_quote_evidence(capture_quote(provider,snapshot,now,clock=lambda:datetime.now(UTC)),now)
                    m5_series = snapshot.get(Timeframe.M5)
                    paper_journal.observe(profile.symbol, m5_series.candles, now,
                                          reconcile_quiet=True, candle_source=m5_series.provider)
                except Exception:
                    LOG.exception('V3_PAPER_OBSERVATION_FAILED | symbol=%s', profile.symbol)
            confirmed_setup_watches = _observe_setup_watches(
                memory, profile.symbol, snapshot, now,
            )
            _observe_rr_retest_watches(
                memory, profile.symbol, snapshot, now,
            )
            _observe_chase_pullback_watches(
                memory, profile.symbol, snapshot, now,
            )
            confirmed_target_breakouts = _observe_target_breakout_watches(
                memory, profile.symbol, snapshot, now,
            )
            market_state = _market_state(snapshot)
            news_macro = intelligence.build(
                profile.symbol, articles, calendar, observations, None,
                now=now, market_state=market_state, assessments=semantic_batch.assessments,
                source_health=news_batch.health, source_metrics=news_batch.metrics,
            )
            events, news, macro = _decision_context(news_macro)
            # The first pass is cache-only. A TwelveData quote is fetched only
            # when every other gate has produced an actionable recommendation.
            freshness = _evaluate_snapshot_freshness(
                provider, profile.symbol, snapshot, refresh_seconds, now,
            )
            execution = _execution_with_freshness(
                provider.execution_quality(snapshot, allow_http=False), freshness,
            )
            analysis = analyze_market(
                snapshot, created_at=now, events=events, news=news, macro_factors=macro,
                execution=execution, news_macro=news_macro, macro_observations=observations,
                confirmed_target_breakouts=confirmed_target_breakouts,
            )
            analysis = _attach_confirmed_setup_watches(
                analysis, confirmed_setup_watches,
            )
            analysis = _apply_data_freshness_gate(
                analysis, profile, provider, snapshot, now, freshness,
            )
            raw_direction = _candidate_raw_direction(analysis)
            if analysis.decision.value in {"BUY", "SELL"}:
                execution = _execution_with_freshness(
                    provider.execution_quality(snapshot, allow_http=True), freshness,
                )
                analysis = analyze_market(
                    snapshot, created_at=now, events=events, news=news, macro_factors=macro,
                    execution=execution, news_macro=news_macro, macro_observations=observations,
                    confirmed_target_breakouts=confirmed_target_breakouts,
                )
                analysis = _attach_confirmed_setup_watches(
                    analysis, confirmed_setup_watches,
                )
                analysis = _apply_data_freshness_gate(
                    analysis, profile, provider, snapshot, now, freshness,
                )
            # Observe the refreshed quote and analysis without altering live decisions.
            if final_ai_enabled and os.getenv("V3_SHADOW_AGENTS_ENABLED", "true").lower() == "true":
                try:
                    from .agents.shadow import observe_analysis
                    from .agents.runtime import relevant_calendar_events
                    observe_analysis(
                        analysis, execution, now=datetime.now(UTC), calendar_batch=calendar_batch,
                        related_events=relevant_calendar_events(profile.symbol, calendar),
                        news_sources_verified=news_batch.metrics.sources_succeeded > 0,
                        journal=paper_journal,
                    )
                except Exception:
                    LOG.exception("V3_SHADOW_REVIEW_FAILED | symbol=%s", profile.symbol)
            safety = assess_signal_safety(analysis) if strict_safety_required else None
            if analysis.decision in {Decision.BUY, Decision.SELL} and safety is not None:
                safety_context = dict(analysis.review_context)
                safety_context["signal_safety"] = {
                    "passed": safety.passed,
                    "blockers": tuple(safety.blockers),
                    "hard_blockers": tuple(safety.hard_blockers),
                    "soft_flags": tuple(safety.soft_flags),
                    "requires_ai_review": safety.requires_ai_review,
                    "warnings": tuple(safety.warnings),
                    "metrics": dict(safety.metrics),
                }
                analysis = replace(analysis, review_context=safety_context)
                safety_result = (
                    "SETUP_WATCH" if safety.hard_blockers
                    else "AI_REVIEW_REQUIRED" if safety.requires_ai_review
                    else "PASS"
                )
                LOG.info(
                    "SIGNAL_SAFETY_GATE | symbol=%s | direction=%s | result=%s | "
                    "hard_blockers=%s | soft_flags=%s | warnings=%s",
                    profile.symbol, analysis.decision.value,
                    safety_result,
                    ",".join(item.split(":", 1)[0] for item in safety.hard_blockers) or "none",
                    ",".join(item.split(":", 1)[0] for item in safety.soft_flags) or "none",
                    ",".join(item.split(":", 1)[0] for item in safety.warnings) or "none",
                )
                if safety.hard_blockers:
                    _register_setup_watch(memory, analysis, safety, now)
                    counts["SETUP_WATCH"] += 1
                    analysis = _safety_watch(analysis, safety.hard_blockers)
                elif safety.requires_ai_review and not openai_enabled:
                    counts["SETUP_WATCH"] += 1
                    analysis = _safety_watch(
                        analysis,
                        (
                            *safety.soft_flags,
                            "AI_REVIEW_REQUIRED: bağlamsal riskler zorunlu AI incelemesi olmadan aşılamaz.",
                        ),
                    )
            trend_path = _trend_path_diagnostic(analysis, raw_direction)
            if trend_path is not None:
                LOG.info(
                    "TREND_PATH | symbol=%s | candidate=%s | path=%s | "
                    "alignment_score=%s | dominant_weight=%s | opposing_weight=%s | "
                    "M5=%s | M15=%s | H1=%s | H4=%s | D1=%s | W1=%s | reason=%s",
                    trend_path["symbol"], trend_path["candidate"], trend_path["path"],
                    trend_path["alignment_score"], trend_path["dominant_weight"],
                    trend_path["opposing_weight"], trend_path["M5"], trend_path["M15"],
                    trend_path["H1"], trend_path["H4"], trend_path["D1"],
                    trend_path["W1"], trend_path["reason"],
                )
            diagnostic = _candidate_diagnostic(
                analysis, raw_direction=raw_direction, execution=execution,
                provider_name=_provider_name_for_diagnostic(provider, profile.symbol),
                freshness=_freshness_diagnostic(
                    provider, profile.symbol, snapshot, refresh_seconds, freshness,
                ),
            )
            if diagnostic is not None:
                candidate_blockers[diagnostic["blocked_at"]] += 1
                if diagnostic["raw_direction"] != "NONE":
                    LOG.info(
                        "CANDIDATE_TRACE | symbol=%s | raw_direction=%s | confidence=%s | "
                        "quality=%s | blocked_at=%s | reason=%s | provider=%s | "
                        "reference_provider=%s | market_open=%s | data_fresh=%s | "
                        "latest_candle=%s | expected_latest_completed_candle=%s | "
                        "candle_age_seconds=%s | freshness_limit_seconds=%s | "
                        "cache_used=%s | refresh_attempted=%s | refresh_result=%s",
                        diagnostic["symbol"], diagnostic["raw_direction"],
                        diagnostic["confidence"], diagnostic["quality"],
                        diagnostic["blocked_at"], diagnostic["reason"],
                        diagnostic["provider"], diagnostic["reference_provider"],
                        diagnostic["market_open"], diagnostic["data_fresh"],
                        diagnostic["latest_candle"], diagnostic["expected_latest_completed_candle"],
                        diagnostic["candle_age_seconds"], diagnostic["freshness_limit_seconds"],
                        diagnostic["cache_used"], diagnostic["refresh_attempted"],
                        diagnostic["refresh_result"],
                    )
                    if diagnostic["blocked_at"] == "TREND_ALIGNMENT":
                        trend_trace = _trend_trace_diagnostic(
                            analysis, diagnostic["raw_direction"],
                        )
                        if trend_trace is not None:
                            LOG.info(
                                "TREND_TRACE | symbol=%s | candidate=%s | M5=%s | M15=%s | "
                                "H1=%s | H4=%s | D1=%s | W1=%s | bull_weight=%s | "
                                "bear_weight=%s | required_alignment=%s | "
                                "actual_alignment=%s | result=BLOCK",
                                trend_trace["symbol"], trend_trace["candidate"],
                                trend_trace["M5"], trend_trace["M15"],
                                trend_trace["H1"], trend_trace["H4"],
                                trend_trace["D1"], trend_trace["W1"],
                                trend_trace["bull_weight"], trend_trace["bear_weight"],
                                trend_trace["required_alignment"],
                                trend_trace["actual_alignment"],
                            )
                if raw_direction in {"BUY", "SELL"}:
                    audit = _analysis_gate_audit(analysis, diagnostic["blocked_at"])
                    LOG.debug(
                        "CANDIDATE_GATE_AUDIT | symbol=%s | direction=%s | confidence=%s | "
                        "quality=%s | trend=%s | structure=%s | volatility=%s | "
                        "price_action=%s | correlation=%s | execution=%s | stop=%s | "
                        "targets=%s | min_rr=%s | first_blocker=%s",
                        profile.symbol, raw_direction, analysis.confidence,
                        analysis.setup_quality.value, audit["trend"], audit["structure"],
                        audit["volatility"], audit["price_action"], audit["correlation"],
                        audit["execution"], audit["stop"], audit["targets"],
                        audit["min_rr"], diagnostic["blocked_at"],
                    )
                    _log_signal_gate_audit(
                        analysis, raw_direction, diagnostic, audit, execution,
                    )
                if _register_rr_retest_watch(
                    memory, analysis, raw_direction, diagnostic, execution, now,
                ):
                    counts["SETUP_WATCH"] += 1
                if _register_target_breakout_watch(
                    memory, analysis, raw_direction, diagnostic, execution, now,
                ):
                    counts["SETUP_WATCH"] += 1
                if _register_chase_pullback_watch(
                    memory, analysis, raw_direction, diagnostic, execution, now,
                ):
                    counts["SETUP_WATCH"] += 1
            if diagnostic is None and raw_direction in {"BUY", "SELL"}:
                _log_signal_gate_audit(
                    analysis, raw_direction,
                    {"blocked_at": "NONE", "reason": "ACTIONABLE"},
                    _analysis_gate_audit(analysis, None), execution,
                )
            distance_metrics = _trade_plan_distance_metrics(analysis)
            distance_reached = (
                analysis.decision in {Decision.BUY, Decision.SELL}
                or diagnostic is not None
                and diagnostic["blocked_at"] == "EXECUTION_DISTANCE"
            )
            if distance_reached and distance_metrics["stop_distance"] != "unknown":
                LOG.info(
                    "EXECUTION_DISTANCE_GATE | symbol=%s | result=%s | unit=%s | "
                    "stop_distance=%s | stop_distance_atr=%s | tp1_distance=%s | "
                    "tp1_distance_atr=%s | minimum_rr=%s | actual_rr=%s",
                    profile.symbol,
                    "BLOCK" if diagnostic and diagnostic["blocked_at"] == "EXECUTION_DISTANCE" else "PASS",
                    distance_metrics["unit"], distance_metrics["stop_distance"],
                    distance_metrics["stop_distance_atr"], distance_metrics["tp1_distance"],
                    distance_metrics["tp1_distance_atr"], distance_metrics["minimum_rr"],
                    distance_metrics["actual_rr"],
                )
            pending_analyses.append({
                "profile": profile, "analysis": analysis,
                "news_macro": news_macro, "now": now,
                "raw_direction": raw_direction, "diagnostic": diagnostic,
                "gate_audit": _analysis_gate_audit(
                    analysis,
                    diagnostic["blocked_at"] if diagnostic is not None else None,
                ),
                "snapshot": snapshot, "group_repair": group_repair,
            })
        except MarketDataUnavailable as exc:
            counts["DATA_UNAVAILABLE"] += 1
            cause = _data_unavailable_cause(exc)
            unavailable_causes[profile.symbol] = cause
            LOG.warning("%s skipped | data unavailable | root_cause=%s | detail=%s", profile.symbol, cause, exc)
        except Exception as exc:
            counts["ERROR"] += 1
            LOG.exception("scan_error symbol=%s error=%s", profile.symbol, exc)
        finally:
            if not data_finished and hasattr(provider, "provider_name"):
                try:
                    if provider.provider_name(profile.symbol) == "twelvedata":
                        twelvedata_seconds += time.monotonic() - data_started
                except Exception:
                    pass
            if analysis_started is not None:
                analysis_seconds += time.monotonic() - analysis_started
    if final_ai_enabled:
        _apply_forced_daily_signal_quota(
            pending_analyses, memory=memory, now=scan_started_at,
        )
    instrument_contexts=None
    if instrument_mode:
        from .instrument_news import route
        from .specialty_feeds import SpecialtyBatch,catalog
        if specialty_batch is None:
            feeds=catalog()
            specialty_batch=SpecialtyBatch(tuple(articles),(),
                {f.key:dict(available=False,status="INJECTED_UNVERIFIED") for f in feeds},
                {f.key:f for f in feeds},scan_started_at)
        instrument_contexts={p.symbol:route(p.symbol,specialty_batch,datetime.now(UTC)) for p in profiles}
        if paper_journal is not None:
            for context in instrument_contexts.values():
                paper_journal.record_instrument_news(context,datetime.now(UTC))
        LOG.info("V3_INSTRUMENT_NEWS_COVERAGE | profiles=%s | verified=%s | shock_blocked=%s",
                 len(instrument_contexts),sum(c["verified"] for c in instrument_contexts.values()),
                 sum(c["blocked"] for c in instrument_contexts.values()))
    signal_pipeline = _finalize_pending_analyses(
        pending_analyses, reviewer=reviewer, researcher=researcher,
        ai_required=ai_required, web_required=web_required,
        memory=memory, cooldown=cooldown, counts=counts,
        quality_counts=quality_counts, provider=provider,
        ai_enabled=openai_enabled,
        paper_only_without_final_ai=not final_ai_enabled,
        paper_journal=paper_journal, calendar_batch=calendar_batch,
        news_sources_verified=news_batch.metrics.sources_succeeded > 0,
        **({"instrument_news":instrument_contexts} if instrument_mode else {}),
        live_execution_required=(
            isinstance(provider, HybridMarketDataProvider)
            and os.getenv("IG_LIVE_EXECUTION_REQUIRED", "true").lower() == "true"
        ),
    )
    if not final_ai_enabled and paper_journal is not None:
        try:
            paper_journal.record_group_scan(profiles,pending_analyses,unavailable_causes,datetime.now(UTC),provider=provider)
        except Exception:
            LOG.exception('V3_MARKET_GROUP_COVERAGE_FAILED')
    _log_signal_funnel(pending_analyses, candidate_blockers, quality_counts)
    _log_signal_starvation_audit(pending_analyses, candidate_blockers)
    _log_near_misses(pending_analyses)
    memory.record_signal_pipeline(scan_started_at, signal_pipeline, quality_counts)
    no_signal_payload = _no_signal_scan_payload(
        pending_analyses, candidate_blockers, signal_pipeline, counts,
        unavailable_causes,
    )
    if hasattr(memory, "record_no_signal_scan"):
        memory.record_no_signal_scan(
            scan_started_at, assets=len(profiles),
            telegram_sent=signal_pipeline.get("telegram_sent", 0),
            payload=no_signal_payload,
        )
        _maybe_send_no_signal_report(memory, scan_started_at)
    starvation = memory.signal_starvation_status(scan_started_at)
    LOG.info(
        "SIGNAL_STARVATION_STATUS | window=24h | scans=%s | "
        "deterministic_actionable=%s | A_plus=%s | A=%s | ai_approved=%s | "
        "telegram_sent=%s | top_blockers=%s | status=%s",
        starvation["scans"], starvation["deterministic_actionable"],
        starvation["A_plus"], starvation["A"], starvation["ai_approved"],
        starvation["telegram_sent"], _top_blockers(candidate_blockers),
        starvation["status"],
    )
    delivery = memory.signal_delivery_status(scan_started_at)
    LOG.info(
        "SIGNAL_DELIVERY_STATUS | window=24h | scans=%s | "
        "deterministic_occurrences=%s | ai_selected=%s | ai_approved=%s | "
        "cooldown_pre_ai_skips=%s | web_budget_blocks=%s | "
        "trade_ai_budget_blocks=%s | telegram_failed=%s | telegram_sent=%s | status=%s",
        delivery["scans"], delivery["deterministic_occurrences"],
        delivery["ai_selected"], delivery["ai_approved"],
        delivery["cooldown_pre_ai_skips"], delivery["web_budget_blocks"],
        delivery["trade_ai_budget_blocks"], delivery["telegram_failed"],
        delivery["telegram_sent"], delivery["status"],
    )
    LOG.info("SCAN_STAGE | stage=twelvedata | seconds=%.4f", twelvedata_seconds)
    LOG.info("SCAN_STAGE | stage=analysis | seconds=%.4f", analysis_seconds)
    LOG.info(
        "CANDIDATE_BLOCKERS | %s",
        " ".join(f"{name}={candidate_blockers[name]}" for name in _CANDIDATE_BLOCKERS),
    )
    _log_market_data_summary(provider, instance_id=_instance_id, scan_id=_scan_id)
    metrics = semantic_batch.metrics
    LOG.info(
        "NEWS_AI | articles=%s | unique_articles=%s | relevant_articles=%s | "
        "articles_analyzed=%s | articles_failed=%s | cache_hits=%s | openai_calls=%s | "
        "successful_calls=%s | failed_calls=%s | instance_id=%s | scan_id=%s",
        metrics.articles, metrics.unique_articles,
        metrics.relevant_articles, metrics.articles_analyzed, metrics.articles_failed,
        metrics.cache_hits, metrics.openai_calls, metrics.successful_calls,
        metrics.failed_calls, _instance_id, _scan_id,
    )
    trade_metrics = reviewer.metrics() if hasattr(reviewer, "metrics") else {}
    LOG.info(
        "TRADE_AI | candidates=%s | cache_hits=%s | openai_calls=%s | "
        "approved=%s | rejected=%s | no_opinion=%s | unavailable=%s",
        trade_metrics.get("candidates", 0), trade_metrics.get("cache_hits", 0),
        trade_metrics.get("openai_calls", 0), trade_metrics.get("approved", 0),
        trade_metrics.get("rejected", 0), trade_metrics.get("no_opinion", 0),
        trade_metrics.get("unavailable", 0),
    )
    web_metrics = researcher.metrics() if researcher is not None and hasattr(researcher, "metrics") else {}
    LOG.info(
        "WEB_RESEARCH | candidates=%s | cache_hits=%s | search_calls=%s | supportive=%s | "
        "contradictory=%s | mixed=%s | no_relevant_info=%s | unavailable=%s",
        web_metrics.get("candidates", 0), web_metrics.get("cache_hits", 0),
        web_metrics.get("search_calls", 0), web_metrics.get("supportive", 0),
        web_metrics.get("contradictory", 0), web_metrics.get("mixed", 0),
        web_metrics.get("no_relevant_info", 0), web_metrics.get("unavailable", 0),
    )
    _log_openai_usage(
        database_path, scan_started_at, metrics, trade_metrics, web_metrics,
        instance_id=_instance_id, scan_id=_scan_id, gateway=openai_gateway,
    )
    LOG.info(json.dumps({
        "event": "scan_complete", "instance_id": _instance_id,
        "scan_id": _scan_id, "assets": len(profiles), **counts,
    }))
    LOG.info(
        "SIGNAL_RATE | date=%s | BUY=%s | SELL=%s | actionable=%s | A_plus=%s | A=%s | B=%s",
        scan_started_at.date().isoformat(), counts["BUY"], counts["SELL"], counts["BUY"] + counts["SELL"],
        quality_counts["A+"], quality_counts["A"], quality_counts["B"],
    )
    for days in (1, 3, 7):
        rate = memory.signal_rate(days, scan_started_at)
        LOG.info("SIGNAL_RATE_ROLLING | window=%sd | BUY=%s | SELL=%s | actionable=%s | A_plus=%s | A=%s", days, rate["BUY"], rate["SELL"], rate["actionable"], rate["A+"], rate["A"])
    _log_realized_winrates(memory)
    if unavailable_causes:
        LOG.info("DATA_UNAVAILABLE_ROOT_CAUSES | %s", json.dumps(unavailable_causes, ensure_ascii=False, sort_keys=True))
    if paper_journal is not None:
        try:
            from . import phase5_daily
            if getattr(paper_journal, "team_lab", False) and phase5_daily.enabled():
                phase5_daily.publish(paper_journal.path, datetime.now(UTC))
        except Exception:
            LOG.exception("PAPER_PHASE5_DAILY_FAILED")
        try:
            from . import paper_report_telegram
            if getattr(paper_journal, "team_lab", False):
                paper_report_telegram.publish(paper_journal.path, datetime.now(UTC), _notify)
        except Exception:
            LOG.exception("PAPER_REPORT_TELEGRAM_FAILED")
        try:
            LOG.info('V3_PAPER_PERFORMANCE | %s', json.dumps(paper_journal.metrics(), allow_nan=False))
            paper_journal.log_diagnostics()
            LOG.info('V3_POSITION_NOTEBOOK | path=%s', paper_journal.export_notebook())
        except Exception:
            LOG.exception('V3_PAPER_PERFORMANCE_UNAVAILABLE')
    LOG.info("SCAN_STAGE | stage=full_scan | seconds=%.4f", time.monotonic() - full_scan_started)
    return counts


def _paper_only_finalization(pending, counts, quality_counts, *, provider=None,
                             journal=None, calendar_batch=None, news_sources_verified=False,
                             instrument_news=None):
    """Use V3 as the final authority for isolated PAPER positions and notices."""
    from .agents.final_gate import finalize_candidate
    from .agents.runtime import relevant_calendar_events
    from .market_groups import interleave_candidates, group_for
    directional = approved = 0
    entry_lab = None
    phase3_lab = None
    from .agents.runtime import PaperJournal
    if (isinstance(journal, PaperJournal) and journal.team_lab
            and os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED", "false").lower() == "true"
            and os.getenv("V3_REFERENCE_DEMO_ENABLED", "false").lower() == "true"):
        try:
            from .phase3_entry import enabled as phase3_enabled
            if phase3_enabled():
                from .phase3_lab import Phase3Lab
                phase3_lab = Phase3Lab(journal.path)
                phase3_lab.conversion_snapshots = {item["snapshot"].symbol:item["snapshot"]
                    for item in pending if item.get("snapshot") is not None}
        except Exception:
            LOG.exception("PAPER_PHASE3_INITIALIZATION_FAILED")
    if (os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED","false").lower()=="true"
            and os.getenv("V3_ENTRY_EXPERIMENTS_ENABLED","true").lower()=="true"
            and isinstance(journal,PaperJournal) and journal.team_lab):
        try:
            from .entry_lab import EntryLab
            entry_lab=EntryLab(journal.path)
        except Exception:
            LOG.exception("V3_ENTRYLAB_INITIALIZATION_FAILED")
    for item in interleave_candidates(pending):
        analysis = item["analysis"]
        quality_counts[analysis.setup_quality.value] += 1
        if (os.getenv("V3_FAMILY_STRATEGIES_ENABLED", "false").lower() == "true"
                or os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED","false").lower()=="true"):
            # Every available snapshot is evaluated, including legacy WAIT/NO_TRADE.
            from .agents.family_gate import finalize_snapshot
            try:
                result = finalize_snapshot(
                    item.get("snapshot"), now=datetime.now(UTC), journal=journal,
                    calendar_batch=calendar_batch,
                    related_events=relevant_calendar_events(analysis.asset, calendar_batch or ()),
                    news_sources_verified=news_sources_verified,provider=provider,
                    quote_clock=lambda:datetime.now(UTC),
                    **(dict(instrument_mode=True,news_context=(instrument_news or {}).get(analysis.asset))
                       if os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED","false").lower()=="true" else {}))
                item['v3_group_result'] = result
                directional += int(result['side'] in {'BUY', 'SELL'})
                approved += int(result.get('paper_opened', False))
            except Exception:
                result = dict(symbol=analysis.asset, side='WAIT', decision='WAIT',
                              blockers=['FAMILY_EVALUATION_FAILED'], findings=[],
                              paper_opened=False, live_trading_allowed=False,
                              telegram_live_signal_allowed=False, ai_api_required=False,
                              strategy_id='family_v2_'+group_for(analysis.asset))
                item['v3_group_result'] = result
                if journal is not None:
                    journal.record_review(result, datetime.now(UTC))
                LOG.exception("V3_FAMILY_EVALUATION_FAILED | symbol=%s", analysis.asset)
            if phase3_lab is not None:
                try:
                    phase3_lab.evaluate(item.get("snapshot"), result, provider, datetime.now(UTC))
                except Exception:
                    LOG.exception("PAPER_PHASE3_SYMBOL_FAILED | symbol=%s", analysis.asset)
            if entry_lab is not None:
                try:
                    entry_lab.evaluate(item.get("snapshot"),now=datetime.now(UTC),provider=provider,
                        calendar_batch=calendar_batch,news_sources_verified=news_sources_verified,
                        news_context=(instrument_news or {}).get(analysis.asset))
                except Exception:
                    LOG.exception("V3_ENTRYLAB_SYMBOL_FAILED | symbol=%s",analysis.asset)
            counts["WAIT"] += 1
            continue
        if analysis.decision not in {Decision.BUY, Decision.SELL}:
            counts[analysis.decision.value] += 1
            continue
        directional += 1
        counts["WAIT"] += 1  # Legacy/live BUY/SELL statistics remain separate.
        if provider is None or journal is None:
            LOG.warning("V3_FINAL_GATE | symbol=%s | result=WAIT | reason=FINAL_INPUTS_UNAVAILABLE",
                        getattr(analysis, "asset", "UNKNOWN"))
            continue
        try:
            from .agents.reference_demo import enabled as reference_demo_enabled
            execution = (None if reference_demo_enabled()
                         else provider.final_execution_quality(item["snapshot"]))
            result = finalize_candidate(
                analysis, execution, now=datetime.now(UTC), journal=journal,
                snapshot=item["snapshot"],
                calendar_batch=calendar_batch,
                related_events=relevant_calendar_events(analysis.asset, calendar_batch or ()),
                news_sources_verified=news_sources_verified,
            )
            item['v3_group_result'] = result
            approved += int(bool(result and result.get("paper_opened")))
        except Exception:
            LOG.exception("V3_FINAL_GATE_FAILED | symbol=%s | result=WAIT", analysis.asset)
    if entry_lab is not None:
        try:
            LOG.info("V3_ENTRYLAB_SCAN | %s",json.dumps(entry_lab.report(datetime.now(UTC)),allow_nan=False))
        except Exception:
            LOG.exception("V3_ENTRYLAB_REPORT_FAILED")
    if phase3_lab is not None:
        try:
            LOG.info("PAPER_PHASE3_SCAN | %s", json.dumps(phase3_lab.report(datetime.now(UTC)), allow_nan=False))
        except Exception:
            LOG.exception("PAPER_PHASE3_REPORT_FAILED")
    delivery = {"attempted": 0, "sent": 0, "failed": 0}
    if journal is not None and os.getenv("V2_TELEGRAM_ENABLED", "false").lower() == "true":
        try:
            delivery = journal.deliver_notifications(_notify, datetime.now(UTC))
        except Exception:
            LOG.exception("V3_PAPER_NOTICE_DELIVERY_FAILED")
    LOG.info(
        "FINAL_APPROVAL_MODE | mode=V3_AGENTS_PAPER | final_ai_enabled=false | "
        "legacy_web_enabled=false | telegram_live_signals=false | candidates=%s | "
        "paper_opened=%s | paper_notices_sent=%s | live_allowed=false",
        directional, approved, delivery["sent"],
    )
    return {
        "deterministic_actionable": directional, "ai_selected": 0,
        "trade_ai_approved": 0, "paper_opened": approved,
        "paper_telegram_sent": delivery["sent"],
        "telegram_attempted": 0, "telegram_sent": 0, "telegram_failed": 0,
    }


def _finalize_pending_analyses(
    pending, *, reviewer, researcher, ai_required: bool, web_required: bool,
    memory, cooldown, counts, quality_counts, provider=None,
    ai_enabled: bool = True, live_execution_required: bool = False,
    paper_only_without_final_ai: bool = False,
    paper_journal=None, calendar_batch=None, news_sources_verified=False, instrument_news=None,
) -> dict[str, int]:
    """Finalize strict candidates; OpenAI is optional, IG execution is not."""
    if paper_only_without_final_ai:
        return _paper_only_finalization(
            pending, counts, quality_counts, provider=provider, journal=paper_journal,
            calendar_batch=calendar_batch, news_sources_verified=news_sources_verified,
            **({"instrument_news":instrument_news} if instrument_news is not None else {}),
        )
    capital_protection = os.getenv("CAPITAL_PROTECTION_MODE", "false").lower() == "true"
    # Controlled throughput bridge: near-threshold RR and strong intraday-trend
    # setups may be promoted to AI review, but never directly to Telegram.
    # The original hard threshold is retained in review_context for auditability.
    pending = _promote_quality_aware_ai_candidates(pending)
    if (
        capital_protection
        and os.getenv(
            "CAPITAL_PROTECTION_OPPORTUNITY_PRIORITY_ENABLED", "true",
        ).lower() == "true"
    ):
        # Priority affects scarce AI/web review order only. It never promotes a
        # WAIT setup, lowers a gate, or creates a signal quota.
        pending = sorted(pending, key=_capital_opportunity_priority_key)
    base_candidates = [
        item for item in pending
        if item["analysis"].decision in {Decision.BUY, Decision.SELL}
        and item["analysis"].setup_quality in {SetupQuality.A, SetupQuality.A_PLUS}
    ]
    try:
        protection_min_confidence = max(0, min(100, int(os.getenv(
            "CAPITAL_PROTECTION_MIN_CONFIDENCE", "68",
        ))))
        performance_window = max(1, int(os.getenv(
            "CAPITAL_PROTECTION_PERFORMANCE_WINDOW", "8",
        )))
        minimum_win_rate = max(0.0, min(100.0, float(os.getenv(
            "CAPITAL_PROTECTION_MIN_WIN_RATE", "40",
        ))))
    except ValueError:
        protection_min_confidence = 68
        performance_window = 8
        minimum_win_rate = 40.0
    strategy_version = os.getenv(
        "CAPITAL_PROTECTION_STRATEGY_VERSION", "strict-v1-20260901",
    ).strip() or "strict-v1-20260901"
    strict_candidates = [
        item for item in base_candidates
        if not capital_protection or (
            item["analysis"].setup_quality == SetupQuality.A_PLUS
            and item["analysis"].confidence >= protection_min_confidence
        )
    ]
    bridge_candidates = [
        item for item in base_candidates
        if item not in strict_candidates and _near_miss_ai_bridge_candidate(item["analysis"])
    ]
    # Cost/quality control: bridge candidates never compete with a normal
    # capital-protection candidate.  Only when the strict lane is empty may
    # the single strongest near-miss consume this scan's Trade AI slot.
    if capital_protection and not strict_candidates and bridge_candidates:
        selected_bridge = _select_ai_review_candidate(bridge_candidates)
        candidates = [selected_bridge] if selected_bridge is not None else []
    else:
        candidates = strict_candidates
    protection_rejected = {
        id(item) for item in base_candidates if item not in candidates
    }
    performance = _safe_strategy_performance(
        memory, strategy_version, performance_window,
    )
    performance_blocked = bool(
        capital_protection
        and os.getenv("CAPITAL_PROTECTION_PERFORMANCE_GUARD_ENABLED", "true").lower() == "true"
        and performance["sample_size"] >= performance_window
        and performance["win_rate"] < minimum_win_rate
    )
    max_losses = max(1, int(os.getenv("MAX_CONSECUTIVE_LOSSES", "3")))
    loss_streak = _safe_consecutive_realized_losses(memory)
    streak_blocked = (
        os.getenv("LOSS_STREAK_PROTECTION_ENABLED", "true").lower() == "true"
        and loss_streak >= max_losses
    )
    if streak_blocked:
        LOG.warning(
            "LOSS_STREAK_GUARD | consecutive_losses=%s | limit=%s | "
            "action=SETUP_WATCH_ONLY",
            loss_streak, max_losses,
        )
    cooldown_blocked: dict[int, object] = {}
    ai_rejection_dedup_blocked: set[int] = set()
    eligible_candidates = []
    for item in candidates:
        status = _cooldown_status_for_decision(
            cooldown, item["profile"].symbol, item["analysis"].decision.value, item["now"]
        )
        if status.allowed:
            eligible_candidates.append(item)
            continue
        cooldown_blocked[id(item)] = status
        LOG.info(
            "AI_CANDIDATE_COOLDOWN_SKIP | symbol=%s | direction=%s | "
            "remaining_seconds=%s | action=SKIP_OPENAI_AND_TELEGRAM",
            item["profile"].symbol, item["analysis"].decision.value,
            getattr(status, "remaining_seconds", 0),
        )
    # Avoid paying repeatedly for essentially the same AI rejection.  The
    # suppression is setup-aware (symbol + direction + nearby reference price),
    # not a blanket symbol ban, and expires quickly.
    if os.getenv("AI_REJECTION_DEDUP_ENABLED", "true").lower() == "true":
        deduped_candidates = []
        for item in eligible_candidates:
            analysis = item["analysis"]
            try:
                is_recent_repeat = memory.recent_ai_rejection_matches(
                    analysis,
                    now=item["now"],
                    lookback_minutes=int(os.getenv("AI_REJECTION_DEDUP_MINUTES", "30")),
                    atr_tolerance=float(os.getenv("AI_REJECTION_DEDUP_ATR", "0.35")),
                )
            except Exception:
                LOG.exception("AI_REJECTION_DEDUP_CHECK_FAILED | symbol=%s", analysis.asset)
                is_recent_repeat = False
            if is_recent_repeat:
                ai_rejection_dedup_blocked.add(id(item))
                LOG.info(
                    "AI_REJECTION_DEDUP_SKIP | symbol=%s | direction=%s | "
                    "lookback_minutes=%s | action=SKIP_WEB_AND_TRADE_AI",
                    analysis.asset, analysis.decision.value,
                    os.getenv("AI_REJECTION_DEDUP_MINUTES", "30"),
                )
                continue
            deduped_candidates.append(item)
        eligible_candidates = deduped_candidates

    selected_candidates = []
    if ai_enabled and not any((streak_blocked, performance_blocked)):
        if capital_protection:
            # No numerical quota: every strict candidate receives an
            # independent AI/web review. Provider and AI budgets fail closed.
            selected_candidates = list(eligible_candidates)
        else:
            selected_candidates = _select_ai_review_candidates(eligible_candidates)
    selected_candidate_ids = {id(item) for item in selected_candidates}
    for item in selected_candidates:
        candidate_analysis = item["analysis"]
        item["ai_review_audit"] = {
            "symbol": item["profile"].symbol,
            "direction": candidate_analysis.decision.value,
            "candidate_confidence": candidate_analysis.confidence,
            "quality": candidate_analysis.setup_quality.value,
            "web_status": "NOT_RUN", "web_bias": "UNKNOWN",
            "web_confidence": 0, "web_summary": "Web araştırması henüz çalışmadı.",
            "ai_verdict": "NOT_RUN", "ai_confidence": 0,
            "ai_reason": "Nihai AI incelemesi henüz çalışmadı.",
            "final_blocker": "PENDING",
        }
    pipeline = {
        "deterministic_actionable": len(candidates), "ai_selected": len(selected_candidates),
        "deterministic_strict": 0,
        "web_passed": 0, "trade_ai_approved": 0,
        "forced_quota_ai_advisory_passed": 0,
        "telegram_attempted": 0, "telegram_sent": 0, "telegram_failed": 0,
        "cooldown_pre_ai_skips": len(cooldown_blocked),
        "ai_rejection_dedup_skips": len(ai_rejection_dedup_blocked),
        "web_budget_blocks": 0, "trade_ai_budget_blocks": 0,
        "live_execution_blocks": 0, "loss_streak_blocks": 0,
    }
    processing_pending = list(selected_candidates) + [
        item for item in pending if id(item) not in selected_candidate_ids
    ]
    for item in processing_pending:
        profile = item["profile"]
        analysis = item["analysis"]
        news_macro = item["news_macro"]
        now = item["now"]
        reviewed_candidate = None
        review = None
        review_persisted = False
        cooldown_claimed_at = None
        delivered = False
        try:
            if id(item) in protection_rejected:
                counts["CAPITAL_PROTECTION_BLOCKED"] += 1
                counts["SETUP_WATCH"] += 1
                analysis = _capital_protection_watch(
                    analysis,
                    f"Yalnız A+ ve en az %{protection_min_confidence} güven kabul ediliyor.",
                )
            elif item in candidates and performance_blocked:
                counts["CAPITAL_PROTECTION_BLOCKED"] += 1
                counts["SETUP_WATCH"] += 1
                analysis = _capital_protection_watch(
                    analysis,
                    f"{strategy_version} son {performance['sample_size']} sonuçta %{performance['win_rate']:.1f} başarıda kaldı; manuel inceleme olmadan yeni sinyal kapalı.",
                )
            elif item in candidates and streak_blocked:
                counts["LOSS_STREAK_BLOCKED"] += 1
                counts["SETUP_WATCH"] += 1
                pipeline["loss_streak_blocks"] += 1
                analysis = _loss_streak_watch(analysis, loss_streak, max_losses)
            elif id(item) in cooldown_blocked:
                counts["COOLDOWN"] += 1
                analysis = _cooldown_wait(analysis)
            elif ai_enabled and item in candidates and id(item) not in selected_candidate_ids:
                counts["AI_REVIEW_BUDGET_NOT_SELECTED"] += 1
                analysis = _ai_review_wait(analysis, "AI_REVIEW_BUDGET_NOT_SELECTED")
            elif id(item) in selected_candidate_ids:
                ai_audit = item["ai_review_audit"]
                web_research = None
                # Spend current-web calls where they add the most value. A+
                # finalists keep mandatory web validation; ordinary A setups
                # use the already-built macro/news context and final Trade AI
                # unless AI_WEB_RESEARCH_REQUIRED_FOR_A is explicitly enabled.
                candidate_web_required = bool(
                    web_required and (
                        analysis.setup_quality == SetupQuality.A_PLUS
                        or os.getenv("AI_WEB_RESEARCH_REQUIRED_FOR_A", "false").lower() == "true"
                    )
                )
                run_optional_web = bool(
                    analysis.setup_quality == SetupQuality.A_PLUS
                    or os.getenv("AI_WEB_RESEARCH_FOR_A", "false").lower() == "true"
                )
                if researcher is not None and (
                    candidate_web_required
                    or (run_optional_web and researcher.should_research(analysis))
                ):
                    web_blocks_before = _component_stage_blocks(
                        researcher, OpenAIStage.WEB_RESEARCH,
                    )
                    web_result = researcher.research_candidate(analysis)
                    pipeline["web_budget_blocks"] += max(
                        0, _component_stage_blocks(researcher, OpenAIStage.WEB_RESEARCH)
                        - web_blocks_before,
                    )
                    web_research = web_result.research
                    analysis = replace(analysis, web_research=web_research)
                    if web_research is not None:
                        ai_audit.update({
                            "web_status": web_research.status.value,
                            "web_bias": web_research.overall_web_bias.value,
                            "web_confidence": web_research.confidence,
                            "web_summary": web_research.summary,
                        })
                required_web_unavailable = candidate_web_required and (
                    (capital_protection and web_research is None)
                    or (
                        web_research is not None
                        and web_research.status == TradeWebResearchStatus.UNAVAILABLE
                    )
                )
                if required_web_unavailable:
                    # Required web validation is a hard prerequisite.  Stop
                    # before the expensive final GPT-5 review and fail closed.
                    counts["WEB_RESEARCH_UNAVAILABLE"] += 1
                    analysis = _ai_review_wait(
                        analysis, "WEB_RESEARCH_UNAVAILABLE",
                    )
                    ai_audit.update({
                        "ai_reason": "Zorunlu güncel web doğrulaması kullanılamadığı için AI son kontrolü çalıştırılmadı.",
                        "final_blocker": "WEB_RESEARCH_UNAVAILABLE",
                    })
                else:
                    if web_research is None or web_research.status != TradeWebResearchStatus.UNAVAILABLE:
                        pipeline["web_passed"] += 1
                    reviewed_candidate = analysis
                    trade_blocks_before = _component_stage_blocks(
                        reviewer, OpenAIStage.TRADE_AI,
                    )
                    review_result = reviewer.review_candidate(analysis)
                    pipeline["trade_ai_budget_blocks"] += max(
                        0, _component_stage_blocks(reviewer, OpenAIStage.TRADE_AI)
                        - trade_blocks_before,
                    )
                    review = review_result.review
                    analysis = replace(analysis, ai_review=review)
                    ai_audit.update({
                        "ai_verdict": review.verdict.value,
                        "ai_confidence": review.confidence,
                        "ai_reason": _trade_review_log_reason(review, web_research),
                        "final_blocker": "PASS",
                    })
                    LOG.info(
                        "AI_TRADE_REVIEW | symbol=%s | candidate=%s | quality=%s | "
                        "verdict=%s | confidence=%s | timing=%s | evidence_balance=%s | "
                        "data_quality=%s | event_risk=%s | correlation=%s | "
                        "session_execution=%s | reason=%s",
                        profile.symbol, analysis.decision.value, analysis.setup_quality.value,
                        review.verdict.value, review.confidence,
                        getattr(review, "timing", "UNKNOWN"),
                        getattr(review, "evidence_balance", "UNKNOWN"),
                        str(bool(getattr(review, "data_quality_acceptable", False))).lower(),
                        str(bool(getattr(review, "event_risk_acceptable", False))).lower(),
                        str(bool(getattr(review, "correlation_consistent", False))).lower(),
                        str(bool(getattr(review, "session_execution_acceptable", False))).lower(),
                        _trade_review_log_reason(review, web_research),
                    )
                    block_code = _ai_block_code(review, required=ai_required)
                    if block_code:
                        context = (
                            analysis.review_context
                            if isinstance(analysis.review_context, dict) else {}
                        )
                        quota_advisory = (
                            context.get("forced_daily_quota") is True
                            and os.getenv(
                                "FORCED_QUOTA_AI_VETO_ENABLED", "false",
                            ).lower() != "true"
                        )
                        if quota_advisory:
                            context = dict(context)
                            context.update({
                                "forced_quota_ai_advisory_override": True,
                                "forced_quota_ai_original_block_code": block_code,
                                "forced_quota_ai_verdict": review.verdict.value,
                            })
                            analysis = replace(analysis, review_context=context)
                            pipeline["forced_quota_ai_advisory_passed"] += 1
                            LOG.warning(
                                "FORCED_QUOTA_AI_ADVISORY | symbol=%s | direction=%s | "
                                "verdict=%s | original_block=%s | action=KEEP_ACTIONABLE | "
                                "live_execution=REQUIRED",
                                profile.symbol, analysis.decision.value,
                                review.verdict.value, block_code,
                            )
                        else:
                            ai_audit["final_blocker"] = block_code
                            counts[block_code] += 1
                            memory.record_ai_review(
                                reviewed_candidate, review, final_decision="WAIT",
                            )
                            review_persisted = True
                            analysis = _ai_review_wait(analysis, block_code)
            elif not ai_enabled and item in candidates:
                if capital_protection:
                    counts["AI_REVIEW_UNAVAILABLE"] += 1
                    analysis = _ai_review_wait(analysis, "AI_REVIEW_UNAVAILABLE")
                else:
                    pipeline["deterministic_strict"] += 1
                    context = dict(analysis.review_context)
                    context["ai_mode"] = "DETERMINISTIC_STRICT"
                    analysis = replace(analysis, review_context=context)

            if analysis.decision in {Decision.BUY, Decision.SELL}:
                context = dict(analysis.review_context)
                context.setdefault("ai_mode", "OPENAI_REVIEW" if ai_enabled else "DETERMINISTIC_STRICT")
                if capital_protection:
                    risk_percent, risk_tier = _capital_protection_risk_profile(analysis)
                    context.update({
                        "capital_protection_mode": True,
                        "paper_only": os.getenv("CAPITAL_PROTECTION_PAPER_ONLY", "false").lower() == "true",
                        "strategy_version": strategy_version,
                        "recommended_risk_percent": risk_percent,
                        "risk_tier": risk_tier,
                    })
                analysis = replace(analysis, review_context=context)
                if live_execution_required:
                    try:
                        live_quality = provider.final_execution_quality(item["snapshot"])
                        live = assess_live_execution(analysis, live_quality, now=datetime.now(UTC))
                    except Exception as exc:
                        live = None
                        live_error = f"IG_LIVE_QUOTE_ERROR: {type(exc).__name__}"
                        LOG.warning(
                            "IG_LIVE_EXECUTION_GATE | symbol=%s | result=SETUP_WATCH | reason=%s",
                            profile.symbol, live_error,
                        )
                        counts["LIVE_EXECUTION_BLOCKED"] += 1
                        counts["SETUP_WATCH"] += 1
                        pipeline["live_execution_blocks"] += 1
                        if id(item) in selected_candidate_ids:
                            item["ai_review_audit"].update({
                                "final_blocker": "LIVE_EXECUTION_BLOCKED",
                                "ai_reason": (
                                    str(item["ai_review_audit"].get("ai_reason", ""))
                                    + f" Son yürütme kontrolü: {live_error}"
                                ).strip(),
                            })
                        analysis = _live_execution_watch(analysis, (live_error,))
                    if live is not None:
                        LOG.info(
                            "IG_LIVE_EXECUTION_GATE | symbol=%s | direction=%s | result=%s | "
                            "mode=%s | fill=%s | rr=%s | quote_age_seconds=%s | "
                            "spread_to_stop=%s | manual_verification_required=%s | blockers=%s",
                            profile.symbol, analysis.decision.value,
                            "PASS" if live.passed else "SETUP_WATCH",
                            live.details.get("execution_mode", "unknown"),
                            live.fill_price if live.fill_price is not None else "unknown",
                            f"{live.actual_rr:.2f}" if live.actual_rr is not None else "unknown",
                            f"{live.quote_age_seconds:.2f}" if live.quote_age_seconds is not None else "unknown",
                            f"{live.spread_to_stop:.4f}" if live.spread_to_stop is not None else "unknown",
                            str(bool(live.details.get("manual_price_verification_required"))).lower(),
                            ",".join(item.split(":", 1)[0] for item in live.blockers) or "none",
                        )
                        delayed_commodity_manual_allowed = bool(
                            capital_protection
                            and profile.symbol in IG_COMMODITY_ASSETS
                            and os.getenv(
                                "CAPITAL_PROTECTION_ALLOW_DELAYED_COMMODITY_M5", "true",
                            ).lower() == "true"
                            and live.details.get("execution_mode")
                            == "IG_CLOSED_M5_MANUAL_VERIFY"
                        )
                        delayed_index_manual_allowed = bool(
                            capital_protection
                            and profile.symbol in IG_INDEX_INTRADAY_ASSETS
                            and os.getenv(
                                "CAPITAL_PROTECTION_ALLOW_DELAYED_INDEX_M5", "true",
                            ).lower() == "true"
                            and live.details.get("execution_mode")
                            in {"IG_CLOSED_M5_MANUAL_VERIFY", "IG_DELAYED_STREAM_MANUAL_VERIFY"}
                        )
                        manual_reference_block = bool(
                            capital_protection
                            and live.details.get("manual_price_verification_required")
                            and not (
                                delayed_commodity_manual_allowed
                                or delayed_index_manual_allowed
                            )
                        )
                        if not live.passed or manual_reference_block:
                            blockers = tuple(live.blockers) + (
                                ("CAPITAL_PROTECTION_REQUIRES_LIVE_BID_ASK",)
                                if manual_reference_block else ()
                            )
                            if id(item) in selected_candidate_ids:
                                item["ai_review_audit"].update({
                                    "final_blocker": "LIVE_EXECUTION_BLOCKED",
                                    "ai_reason": (
                                        str(item["ai_review_audit"].get("ai_reason", ""))
                                        + " Son yürütme kontrolü: "
                                        + "; ".join(blockers)
                                    ).strip(),
                                })
                            counts["LIVE_EXECUTION_BLOCKED"] += 1
                            counts["SETUP_WATCH"] += 1
                            pipeline["live_execution_blocks"] += 1
                            analysis = _live_execution_watch(analysis, blockers)
                        else:
                            context = dict(analysis.review_context)
                            context["live_execution"] = dict(live.details)
                            analysis = replace(analysis, review_context=context)
            quality_counts[analysis.setup_quality.value] += 1
            counts[analysis.decision.value] += 1
            LOG.info(json.dumps({
                "symbol": profile.symbol, "decision": analysis.decision.value,
                "confidence": analysis.confidence,
                "news_macro": news_macro.narrative,
            }))
            if id(item) in selected_candidate_ids:
                item["ai_review_audit"]["final_decision"] = analysis.decision.value
            if analysis.decision.value not in {"BUY", "SELL"}:
                if reviewed_candidate is not None and review is not None and not review_persisted:
                    memory.record_ai_review(
                        reviewed_candidate, review, final_decision="WAIT",
                    )
                continue
            if review is not None and review.verdict == TradeAIVerdict.APPROVE:
                pipeline["trade_ai_approved"] += 1
            cooldown_status = _cooldown_status_for_decision(
                cooldown, profile.symbol, analysis.decision.value, now
            )
            if not cooldown_status.allowed:
                counts["COOLDOWN"] += 1
                if id(item) in selected_candidate_ids:
                    item["ai_review_audit"].update({
                        "final_blocker": "COOLDOWN",
                        "final_decision": "COOLDOWN",
                    })
                if reviewed_candidate is not None and review is not None and not review_persisted:
                    memory.record_ai_review(
                        reviewed_candidate, review, final_decision="COOLDOWN",
                    )
                LOG.info(
                    "SIGNAL_COOLDOWN | symbol=%s | candidate=%s | last_alert=%s | "
                    "remaining_seconds=%s | action=BLOCK_TELEGRAM",
                    profile.symbol, analysis.decision.value,
                    cooldown_status.last_direction, cooldown_status.remaining_seconds,
                )
                continue
            context = (
                analysis.review_context
                if isinstance(analysis.review_context, dict) else {}
            )
            quota_repeat_minutes = (
                max(1, int(os.getenv(
                    "FORCED_QUOTA_REPEAT_SUPPRESSION_MINUTES", "180",
                )))
                if context.get("forced_daily_quota") is True else 0
            )
            if hasattr(cooldown, "claim"):
                claim_status = cooldown.claim(
                    profile.symbol, analysis.decision.value, now=now,
                    minimum_minutes=quota_repeat_minutes,
                )
                if not claim_status.allowed:
                    counts["COOLDOWN"] += 1
                    if id(item) in selected_candidate_ids:
                        item["ai_review_audit"].update({
                            "final_blocker": "COOLDOWN",
                            "final_decision": "COOLDOWN",
                        })
                    LOG.warning(
                        "SIGNAL_DUPLICATE_SUPPRESSED | symbol=%s | candidate=%s | "
                        "forced_quota=%s | remaining_seconds=%s | "
                        "action=BLOCK_TELEGRAM_BEFORE_SEND",
                        profile.symbol, analysis.decision.value,
                        str(context.get("forced_daily_quota") is True).lower(),
                        claim_status.remaining_seconds,
                    )
                    continue
                cooldown_claimed_at = now
            analysis_id = memory.record(analysis)
            if reviewed_candidate is not None and review is not None and not review_persisted:
                memory.record_ai_review(
                    reviewed_candidate, review, analysis_id=analysis_id,
                    final_decision=analysis.decision.value,
                )
            telegram_enabled = os.getenv("V2_TELEGRAM_ENABLED", "false").lower() == "true"
            if telegram_enabled:
                pipeline["telegram_attempted"] += 1
                LOG.info(
                    "TELEGRAM_SEND_ATTEMPT | symbol=%s | decision=%s | quality=%s | "
                    "confidence=%s | signal_id=%s",
                    profile.symbol, analysis.decision.value, analysis.setup_quality.value,
                    analysis.confidence, analysis_id,
                )
            _TELEGRAM_DELIVERY_META.update(
                http_status=None, error_type="UNAVAILABLE",
                chunks_total=0, chunks_sent=0, partial_delivery=False,
            )
            delivered = _notify(
                render_telegram_analysis(analysis), symbol=profile.symbol,
                decision=analysis.decision.value, confidence=analysis.confidence,
            )
            if hasattr(memory, "record_delivery"):
                memory.record_delivery(
                    analysis_id, attempted=telegram_enabled, sent=delivered,
                    error_type=None if delivered else str(_TELEGRAM_DELIVERY_META.get("error_type") or "DELIVERY_NOT_CONFIRMED") if telegram_enabled else "DISABLED",
                    http_status=_TELEGRAM_DELIVERY_META.get("http_status"),
                    sent_at=datetime.now(UTC) if delivered else None,
                )
            if delivered:
                memory.register_pending_signal(analysis_id, analysis)
                _refresh_sent_trade_journal(memory)
                pipeline["telegram_sent"] += 1
                if cooldown_claimed_at is None:
                    cooldown.mark_sent(profile.symbol, analysis.decision.value, now=now)
            elif telegram_enabled:
                pipeline["telegram_failed"] += 1
                if id(item) in selected_candidate_ids:
                    item["ai_review_audit"].update({
                        "final_blocker": "TELEGRAM_DELIVERY_FAILED",
                        "final_decision": "DELIVERY_FAILED",
                    })
            elif id(item) in selected_candidate_ids:
                item["ai_review_audit"].update({
                    "final_blocker": "TELEGRAM_DISABLED",
                    "final_decision": "DELIVERY_DISABLED",
                })
            if not delivered and cooldown_claimed_at is not None:
                try:
                    cooldown.release_claim(
                        profile.symbol, analysis.decision.value,
                        claimed_at=cooldown_claimed_at,
                    )
                finally:
                    cooldown_claimed_at = None
            if telegram_enabled:
                LOG.info(
                    "TELEGRAM_SEND_RESULT | symbol=%s | signal_id=%s | success=%s | "
                    "http_status=%s | error_type=%s | chunks_sent=%s | "
                    "chunks_total=%s | partial_delivery=%s",
                    profile.symbol, analysis_id, str(delivered).lower(),
                    _TELEGRAM_DELIVERY_META.get("http_status") or "unknown",
                    "none" if delivered else _TELEGRAM_DELIVERY_META.get("error_type") or "DELIVERY_NOT_CONFIRMED",
                    _TELEGRAM_DELIVERY_META.get("chunks_sent", 0),
                    _TELEGRAM_DELIVERY_META.get("chunks_total", 0),
                    str(bool(_TELEGRAM_DELIVERY_META.get("partial_delivery"))).lower(),
                )
        except Exception as exc:
            if cooldown_claimed_at is not None and hasattr(cooldown, "release_claim"):
                try:
                    cooldown.release_claim(
                        profile.symbol, analysis.decision.value,
                        claimed_at=cooldown_claimed_at,
                    )
                except Exception:
                    LOG.exception(
                        "SIGNAL_COOLDOWN_CLAIM_RELEASE_FAILED | symbol=%s",
                        profile.symbol,
                    )
            counts["ERROR"] += 1
            LOG.exception("scan_finalize_error symbol=%s error=%s", profile.symbol, exc)
    LOG.info(
        "SIGNAL_PIPELINE | mode=%s | deterministic_actionable=%s | "
        "deterministic_strict=%s | ai_selected=%s | "
        "web_passed=%s | trade_ai_approved=%s | forced_quota_ai_advisory_passed=%s | "
        "telegram_attempted=%s | "
        "telegram_sent=%s | telegram_failed=%s | cooldown_pre_ai_skips=%s | "
        "ai_rejection_dedup_skips=%s | web_budget_blocks=%s | trade_ai_budget_blocks=%s | "
        "live_execution_blocks=%s | loss_streak_blocks=%s",
        "OPENAI_REVIEW" if ai_enabled else "DETERMINISTIC_STRICT",
        pipeline["deterministic_actionable"], pipeline["deterministic_strict"],
        pipeline["ai_selected"],
        pipeline["web_passed"], pipeline["trade_ai_approved"],
        pipeline["forced_quota_ai_advisory_passed"],
        pipeline["telegram_attempted"], pipeline["telegram_sent"],
        pipeline["telegram_failed"], pipeline["cooldown_pre_ai_skips"],
        pipeline.get("ai_rejection_dedup_skips", 0),
        pipeline["web_budget_blocks"], pipeline["trade_ai_budget_blocks"],
        pipeline["live_execution_blocks"], pipeline["loss_streak_blocks"],
    )
    return pipeline


def _cooldown_status_for_decision(cooldown, symbol: str, decision: str, now: datetime):
    """Use direction-aware cooldowns while remaining compatible with legacy/test adapters."""
    try:
        return cooldown.status(symbol, decision, now=now)
    except TypeError:
        return cooldown.status(symbol, now=now)


def _component_stage_blocks(component, stage: OpenAIStage) -> int:
    gateway = getattr(component, "gateway", None)
    if gateway is None or not hasattr(gateway, "stage_blocks"):
        return 0
    return int(gateway.stage_blocks(stage))


def _ai_review_selection_key(item):
    analysis = item["analysis"]
    quality = 2 if analysis.setup_quality == SetupQuality.A_PLUS else 1
    safety = (
        analysis.review_context.get("signal_safety", {})
        if isinstance(analysis.review_context, dict) else {}
    )
    soft_risk_count = (
        len(safety.get("soft_flags", ())) if isinstance(safety, dict) else 0
    )
    validation = analysis.trade_plan_validation
    actual_rr = _primary_target_rr(validation, require_valid=True)
    commodity_priority = 0 if analysis.asset in {"XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS"} else 1
    return (-quality, -analysis.confidence, commodity_priority, soft_risk_count, -actual_rr, analysis.asset)


def _select_ai_review_candidates(candidates, limit: int | None = None):
    if not candidates:
        return []
    if limit is None:
        try:
            limit = int(os.getenv("AI_MAX_CANDIDATES_PER_SCAN", "5"))
        except ValueError:
            limit = 5
    limit = max(1, min(5, int(limit)))
    return sorted(candidates, key=_ai_review_selection_key)[:limit]


def _select_ai_review_candidate(candidates):
    selected = _select_ai_review_candidates(candidates, limit=1)
    return selected[0] if selected else None


def _near_miss_ai_bridge_candidate(analysis) -> bool:
    if os.getenv("AI_NEAR_MISS_SAFETY_BRIDGE_ENABLED", "true").lower() != "true":
        return False
    if analysis.decision not in {Decision.BUY, Decision.SELL}:
        return False
    if analysis.setup_quality not in {SetupQuality.A, SetupQuality.A_PLUS}:
        return False
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    safety = context.get("signal_safety")
    if not isinstance(safety, dict) or not bool(safety.get("passed")):
        return False
    metrics = safety.get("metrics")
    if not isinstance(metrics, dict) or not bool(metrics.get("near_miss_ai_bridge")):
        return False
    validation = analysis.trade_plan_validation
    if validation is None or not validation.is_valid or not validation.tp_rr_values:
        return False
    try:
        # Safety bridge must respect the same validated RR floor as the scalp
        # trade plan. Requiring a hidden 2.0R here starves otherwise valid
        # A/A+ plans after they have already passed the configured scalp RR floor.
        min_rr = float(validation.minimum_rr)
        min_conf = int(os.getenv("AI_NEAR_MISS_MIN_CONFIDENCE", "54"))
    except ValueError:
        min_rr, min_conf = float(validation.minimum_rr), 54
    return analysis.confidence >= min_conf and float(validation.tp_rr_values[0]) + 1e-9 >= min_rr


def _promote_quality_aware_ai_candidates(pending):
    """Promote only narrow near-miss setups into mandatory AI review.

    This does not create quota signals and does not weaken the normal profile
    RR floor globally.  Promotions are AI-only and remain subject to web, final
    Trade AI, execution, cooldown and delivery gates.
    """
    if os.getenv("QUALITY_AWARE_AI_BRIDGE_ENABLED", "true").lower() != "true":
        return pending
    try:
        rr_ratio = max(0.90, min(0.99, float(os.getenv("AI_RR_NEAR_MISS_RATIO", "0.95"))))
        absolute_rr_floor = max(1.0, float(os.getenv("AI_RR_NEAR_MISS_ABSOLUTE_FLOOR", "1.50")))
        min_conf = max(55, min(100, int(os.getenv("AI_RR_NEAR_MISS_MIN_CONFIDENCE", "72"))))
        trend_min_conf = max(55, min(100, int(os.getenv("AI_INTRADAY_TREND_BRIDGE_MIN_CONFIDENCE", "70"))))
    except ValueError:
        rr_ratio, absolute_rr_floor, min_conf, trend_min_conf = 0.95, 1.50, 72, 70

    result = []
    for item in pending:
        analysis = item["analysis"]
        diagnostic = item.get("diagnostic") or {}
        raw_direction = item.get("raw_direction")
        context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
        validation = analysis.trade_plan_validation
        promoted = None

        # RR near-miss bridge.  Example: 1.56 vs 1.60 may be reviewed;
        # 0.10 vs 1.80 remains blocked. Standard 1.50 forex RR is never lowered.
        if (
            raw_direction in {"BUY", "SELL"}
            and diagnostic.get("blocked_at") == "MIN_RR"
            and validation is not None
            and validation.tp_rr_values
            and analysis.confidence >= min_conf
            and context.get("trend_path") in {"STRICT", "PULLBACK_CONTINUATION"}
            and context.get("confirmation_tier") == "STRONG_CONFIRMATION"
            and context.get("price_action_contradiction") is not True
            and context.get("regime_gate_actual") not in {"manipulation", "unknown", "news_driven"}
        ):
            try:
                actual_rr = float(validation.tp_rr_values[0])
                original_min_rr = float(validation.minimum_rr)
            except (TypeError, ValueError, IndexError):
                actual_rr = original_min_rr = 0.0
            tolerance_floor = max(absolute_rr_floor, original_min_rr * rr_ratio)
            if tolerance_floor <= actual_rr < original_min_rr:
                new_validation = replace(
                    validation,
                    is_valid=True,
                    minimum_rr=tolerance_floor,
                    problems=tuple(
                        problem for problem in validation.problems
                        if "RR" not in str(problem).upper() and "RISK" not in str(problem).upper()
                    ),
                    notes=tuple(validation.notes) + (
                        f"AI_RR_NEAR_MISS: profil minimum RR {original_min_rr:.2f}; "
                        f"AI-only tolerans tabanı {tolerance_floor:.2f}; gerçek RR {actual_rr:.2f}.",
                    ),
                )
                new_context = dict(context)
                new_context.update({
                    "quality_aware_ai_bridge": True,
                    "ai_bridge_type": "RR_NEAR_MISS",
                    "original_minimum_rr": original_min_rr,
                    "effective_ai_review_rr_floor": tolerance_floor,
                    "actual_rr": actual_rr,
                    "ai_review_required": True,
                })
                promoted = replace(
                    analysis,
                    decision=Decision.BUY if raw_direction == "BUY" else Decision.SELL,
                    setup_quality=SetupQuality.A_PLUS,
                    trade_plan_validation=new_validation,
                    review_context=new_context,
                    summary=(
                        f"{raw_direction}: güçlü A+ setup profil RR eşiğinin çok az altında; "
                        "yalnız zorunlu web + AI incelemesine yükseltildi."
                    ),
                )
                LOG.info(
                    "AI_RR_NEAR_MISS_BRIDGE | symbol=%s | direction=%s | confidence=%s | "
                    "actual_rr=%.2f | original_min_rr=%.2f | ai_floor=%.2f | action=AI_ONLY",
                    analysis.asset, raw_direction, analysis.confidence, actual_rr,
                    original_min_rr, tolerance_floor,
                )

        # Strong intraday trend bridge.  This lane requires a complete valid
        # trade plan; it cannot invent a stop/target for an early trend reject.
        if promoted is None and (
            raw_direction in {"BUY", "SELL"}
            and diagnostic.get("blocked_at") == "TREND_ALIGNMENT"
            and validation is not None
            and validation.is_valid
            and validation.tp_rr_values
            and analysis.confidence >= trend_min_conf
            and context.get("confirmation_tier") == "STRONG_CONFIRMATION"
            and context.get("price_action_contradiction") is not True
            and context.get("regime_gate_actual") not in {"manipulation", "unknown", "news_driven"}
        ):
            trends = context.get("timeframe_trends")
            trends = trends if isinstance(trends, dict) else {}
            expected = "bullish" if raw_direction == "BUY" else "bearish"
            m15 = str(trends.get("15m", "")).lower()
            h1 = str(trends.get("1h", "")).lower()
            h4 = str(trends.get("4h", "")).lower()
            try:
                actual_rr = float(validation.tp_rr_values[0])
                minimum_rr = float(validation.minimum_rr)
            except (TypeError, ValueError, IndexError):
                actual_rr = 0.0; minimum_rr = 999.0
            if m15 == expected and h1 == expected and h4 in {expected, "neutral", ""} and actual_rr >= minimum_rr:
                new_context = dict(context)
                new_context.update({
                    "quality_aware_ai_bridge": True,
                    "ai_bridge_type": "INTRADAY_TREND",
                    "ai_review_required": True,
                })
                promoted = replace(
                    analysis,
                    decision=Decision.BUY if raw_direction == "BUY" else Decision.SELL,
                    setup_quality=SetupQuality.A_PLUS,
                    review_context=new_context,
                    summary=(
                        f"{raw_direction}: M15+H1 intraday trend güçlü ve H4 karşı değil; "
                        "yüksek zaman dilimi çatışması zorunlu web + AI incelemesine bırakıldı."
                    ),
                )
                LOG.info(
                    "AI_INTRADAY_TREND_BRIDGE | symbol=%s | direction=%s | confidence=%s | "
                    "M15=%s | H1=%s | H4=%s | rr=%.2f | action=AI_ONLY",
                    analysis.asset, raw_direction, analysis.confidence, m15, h1, h4, actual_rr,
                )

        if promoted is not None:
            item = dict(item)
            item["analysis"] = promoted
            item["quality_aware_ai_bridge"] = True
        result.append(item)
    return result


def _capital_protection_risk_profile(analysis) -> tuple[float, str]:
    """Return a quality-sensitive risk suggestion without assuming balance/lot."""
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    review = analysis.ai_review
    ai_confidence = int(getattr(review, "confidence", 0) or 0)
    strong_confirmation = context.get("confirmation_tier") == "STRONG_CONFIRMATION"
    favorable_regime = analysis.regime in {
        MarketRegime.STRONG_TREND, MarketRegime.BREAKOUT, MarketRegime.EXPANSION,
    }
    try:
        base = max(0.1, min(2.0, float(os.getenv(
            "CAPITAL_PROTECTION_BASE_RISK_PERCENT", "0.50",
        ))))
        standard = max(base, min(2.0, float(os.getenv(
            "CAPITAL_PROTECTION_STANDARD_RISK_PERCENT", "0.75",
        ))))
        top = max(standard, min(2.0, float(os.getenv(
            "CAPITAL_PROTECTION_TOP_RISK_PERCENT", "1.00",
        ))))
    except ValueError:
        base, standard, top = 0.50, 0.75, 1.00
    if (
        analysis.confidence >= 85 and ai_confidence >= 85
        and strong_confirmation and favorable_regime
    ):
        return top, "SEÇKİN"
    if (
        analysis.confidence >= 80 and ai_confidence >= 80
        and favorable_regime
    ):
        return standard, "STANDART"
    return base, "TEMKİNLİ"


def _capital_opportunity_priority_key(item) -> tuple[int, int, int, str]:
    """Review high-opportunity markets first without weakening eligibility."""
    profile = item["profile"]
    analysis = item["analysis"]
    symbol = str(getattr(profile, "symbol", analysis.asset))
    preferred_symbols = {
        "XAU/USD": 0, "XAG/USD": 1,
        "BRENT": 2, "WTI": 3, "NATGAS": 4,
        "NAS100": 5, "SPX500": 6, "US30": 7, "GER40": 8, "UK100": 9,
    }
    asset_class = getattr(profile, "asset_class", None)
    class_name = str(getattr(asset_class, "value", asset_class or "")).lower()
    class_rank = {"metal": 0, "energy": 1, "index": 2, "forex": 3}.get(
        class_name, 4,
    )
    return (
        preferred_symbols.get(symbol, 100),
        class_rank,
        -int(analysis.confidence),
        symbol,
    )


def _apply_forced_daily_signal_quota(pending, *, memory, now: datetime) -> int:
    """Promote strong low-RR near misses until the configured daily band target.

    This path cannot invent a direction, bypass stale/closed execution, use a
    manipulation/unknown regime, move the structural stop, or lower configured
    RR without explicitly marking the controlled relaxation. It may ignore one
    nearby barrier and use an already-calculated farther real target. For an
    otherwise strict setup it may also use the selected real target down to the
    configured quota RR floor. Final AI and live IG checks still run afterwards.
    """
    # Fail safe for upgraded deployments: an old Render environment may still
    # carry FORCED_DAILY_SIGNAL_QUOTA_ENABLED=true. Absence of the new capital
    # policy flag must disable quota promotion rather than revive it.
    if os.getenv("CAPITAL_PROTECTION_MODE", "false").lower() == "true":
        LOG.warning("FORCED_QUOTA_DISABLED | reason=CAPITAL_PROTECTION_MODE")
        return 0
    if os.getenv("FORCED_DAILY_SIGNAL_QUOTA_ENABLED", "false").lower() != "true":
        return 0
    try:
        daily_minimum = max(0, int(os.getenv("FORCED_DAILY_SIGNAL_MINIMUM", "5")))
        daily_maximum = max(
            daily_minimum, int(os.getenv("FORCED_DAILY_SIGNAL_MAXIMUM", "10")),
        )
        # The old release documented TARGET=5, which must not silently keep a
        # newly upgraded deployment capped at five. The band maximum is now the
        # pacing target; FORCED_DAILY_SIGNAL_TARGET is intentionally deprecated.
        target = daily_maximum
        daily_count = int(memory.daily_signal_count(
            now,
            timezone_offset_hours=int(os.getenv("SIGNAL_DAY_TIMEZONE_OFFSET_HOURS", "3")),
        ))
        minimum_confidence = max(
            55, min(100, int(os.getenv("FORCED_QUOTA_MIN_CONFIDENCE", "62"))),
        )
        maximum_opposing = max(
            0, min(100, int(os.getenv("FORCED_QUOTA_MAX_OPPOSING_WEIGHT", "25"))),
        )
        per_scan = max(1, int(os.getenv("FORCED_QUOTA_PROMOTIONS_PER_SCAN", "1")))
        quota_rr_floor = max(
            1.0, float(os.getenv("FORCED_QUOTA_MIN_REAL_RR", "1.25")),
        )
        quota_ai_veto_enabled = os.getenv(
            "FORCED_QUOTA_AI_VETO_ENABLED", "false",
        ).lower() == "true"
        recent_rejections = (
            memory.recent_ai_rejected_symbols(
                now,
                lookback_minutes=int(os.getenv(
                    "FORCED_QUOTA_AI_REJECT_COOLDOWN_MINUTES", "90",
                )),
            )
            if quota_ai_veto_enabled else set()
        )
    except (TypeError, ValueError):
        LOG.error("FORCED_QUOTA_CONFIG_INVALID | action=DISABLED_FOR_SCAN")
        return 0
    deficit = max(0, target - daily_count)
    if daily_count >= daily_maximum:
        LOG.info(
            "FORCED_QUOTA_STATUS | band=%s-%s | target=%s | daily_signals=%s | "
            "deficit=0 | result=DAILY_MAXIMUM_REACHED",
            daily_minimum, daily_maximum, target, daily_count,
        )
        return 0
    if deficit == 0:
        LOG.info(
            "FORCED_QUOTA_STATUS | band=%s-%s | target=%s | daily_signals=%s | "
            "deficit=0 | result=TARGET_REACHED",
            daily_minimum, daily_maximum, target, daily_count,
        )
        return 0

    eligible = []
    rejected = Counter()
    for item in pending:
        analysis = item["analysis"]
        diagnostic = item.get("diagnostic") or {}
        direction = item.get("raw_direction")
        context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
        audit = item.get("gate_audit") or context.get("decision_gate_audit") or {}
        validation = analysis.trade_plan_validation
        watch = getattr(validation, "target_breakout_watch", None)
        if analysis.asset in recent_rejections:
            rejected["RECENT_AI_REJECTION"] += 1
            continue
        if direction not in {"BUY", "SELL"}:
            rejected["NO_DIRECTION"] += 1
            continue
        if diagnostic.get("blocked_at") != "MIN_RR":
            rejected["NOT_MIN_RR"] += 1
            continue
        if not _quota_truthy(diagnostic.get("market_open")):
            rejected["MARKET_CLOSED"] += 1
            continue
        if not _quota_truthy(diagnostic.get("data_fresh")):
            rejected["STALE_DATA"] += 1
            continue
        if context.get("trend_path") != "STRICT":
            rejected["TREND_NOT_STRICT"] += 1
            continue
        if context.get("confirmation_tier") not in {
            "NORMAL_CONFIRMATION", "STRONG_CONFIRMATION",
        }:
            rejected["CONFIRMATION_WEAK"] += 1
            continue
        if context.get("regime_gate_actual") in {"manipulation", "unknown", "news_driven"}:
            rejected["UNSAFE_REGIME"] += 1
            continue
        if context.get("price_action_contradiction") is True:
            rejected["PRICE_ACTION_CONTRADICTION"] += 1
            continue
        try:
            opposing = int(context.get("trend_opposing_weight", 100))
            contradictions = int(context.get("confirmation_contradictions", 99))
            current_rr = float(validation.tp_rr_values[0])
        except (AttributeError, IndexError, TypeError, ValueError):
            rejected["INVALID_PLAN_METRICS"] += 1
            continue
        farther_rr = None
        if watch is not None:
            try:
                farther_rr = float(watch.farther_target_rr)
            except (AttributeError, TypeError, ValueError):
                farther_rr = None
        use_farther_target = (
            farther_rr is not None and farther_rr >= float(validation.minimum_rr)
        )
        use_relaxed_real_target = current_rr >= quota_rr_floor
        if not use_farther_target and not use_relaxed_real_target:
            rejected["NO_REAL_TARGET_ABOVE_QUOTA_RR"] += 1
            continue
        if analysis.confidence < minimum_confidence or opposing > maximum_opposing:
            rejected["CONFIDENCE_OR_OPPOSITION"] += 1
            continue
        if contradictions > 1:
            rejected["TOO_MANY_CONTRADICTIONS"] += 1
            continue
        required_passes = (
            "volatility", "execution", "trend", "structure",
            "price_action", "correlation", "stop", "targets",
        )
        if not isinstance(audit, dict) or any(audit.get(gate) != "PASS" for gate in required_passes):
            rejected["PRIOR_GATE_NOT_PASS"] += 1
            continue
        tier_score = 2 if context.get("confirmation_tier") == "STRONG_CONFIRMATION" else 1
        eligible.append((
            -tier_score, -analysis.confidence, opposing,
            -(farther_rr if use_farther_target else current_rr),
            -current_rr, analysis.asset, use_farther_target, item,
        ))

    promoted = 0
    for *_, use_farther_target, item in sorted(eligible)[:min(deficit, per_scan)]:
        original = item["analysis"]
        validation = original.trade_plan_validation
        watch = validation.target_breakout_watch
        direction = item["raw_direction"]
        side = 1.0 if direction == "BUY" else -1.0
        reference = float(validation.reference_price)
        stop_distance = float(validation.stop_distance)
        stop_price = reference - side * stop_distance
        current_rr = float(validation.tp_rr_values[0])
        target_price = (
            float(watch.farther_target_price)
            if use_farther_target
            else reference + side * current_rr * stop_distance
        )
        farther_rr = abs(target_price - reference) / stop_distance
        entry_padding = max(0.0, float(validation.setup_atr)) * 0.05
        target_detail = TradeTarget(
            target_price=target_price,
            rr=farther_rr,
            distance=abs(target_price - reference),
            atr_multiple=(
                abs(target_price - reference) / validation.setup_atr
                if validation.setup_atr > 0 else 0.0
            ),
            source_zone=(
                f"Kota uzak hedefi; yakın {watch.zone_timeframe.value} {watch.zone_label} aşılacak"
                if use_farther_target
                else "Kota kontrollü RR; seçilmiş gerçek karşıt yapısal bölge"
            ),
            rationale=(
                "Günlük sinyal bandı için mevcut uzak gerçek yapısal hedef."
                if use_farther_target
                else "Günlük sinyal bandı için kontrollü düşük-RR gerçek yapısal hedef."
            ),
        )
        idea = TradeIdea(
            entry_low=max(1e-12, reference - entry_padding),
            entry_high=reference + entry_padding,
            invalidation=stop_price,
            targets=(target_price,),
            risk_note=(
                (
                    "ZORUNLU KOTA SİNYALİ: Yakın karşıt bölge kırılım teyidi beklenmeden "
                    "uzak yapısal hedef kullanıldı; normal sinyalden daha yüksek risklidir."
                    if use_farther_target
                    else "ZORUNLU KOTA SİNYALİ: Profil minimumunun altında fakat gerçek "
                    "yapısal hedefe dayalı kontrollü RR kullanıldı; daha yüksek risklidir."
                )
            ),
            target_rationales=(target_detail.rationale,),
            reference_price=reference,
            reference_price_source=validation.reference_price_source,
            setup_atr=validation.setup_atr,
            target_details=(target_detail,),
        )
        quota_validation = TradePlanValidation(
            is_valid=True,
            reference_price=reference,
            reference_price_source=validation.reference_price_source,
            setup_atr=validation.setup_atr,
            stop_distance=stop_distance,
            stop_atr_multiple=validation.stop_atr_multiple,
            stop_percent=validation.stop_percent,
            minimum_rr=(validation.minimum_rr if use_farther_target else quota_rr_floor),
            tp_rr_values=(farther_rr,),
            problems=(),
            notes=tuple(validation.notes) + (
                (
                    "FORCED_DAILY_QUOTA: Yakın karşıt bölge atlanarak mevcut uzak gerçek hedef seçildi."
                    if use_farther_target
                    else f"FORCED_DAILY_QUOTA: Gerçek yapısal hedef için kontrollü RR tabanı {quota_rr_floor:.2f} uygulandı."
                ),
            ),
            target_breakout_watch=watch,
        )
        context = dict(original.review_context)
        tier = str(context.get("confirmation_tier"))
        context.update({
            "forced_daily_quota": True,
            "forced_quota_daily_minimum": daily_minimum,
            "forced_quota_daily_maximum": daily_maximum,
            "forced_quota_target": target,
            "forced_quota_daily_count_before": daily_count,
            "forced_quota_mode": "FAR_TARGET" if use_farther_target else "CONTROLLED_RR",
            "forced_quota_original_minimum_rr": validation.minimum_rr,
            "forced_quota_effective_minimum_rr": quota_validation.minimum_rr,
            "forced_quota_bypassed_zone": ({
                "timeframe": watch.zone_timeframe.value,
                "label": watch.zone_label,
                "lower": watch.zone_lower,
                "upper": watch.zone_upper,
            } if use_farther_target else None),
            "forced_quota_farther_rr": farther_rr,
        })
        promoted_analysis = replace(
            original,
            decision=Decision.BUY if direction == "BUY" else Decision.SELL,
            summary=(
                f"{direction}: günlük 5-10 sinyal bandı için en güçlü düşük-RR yakın kaçan "
                "aday, gerçek yapısal hedef ve değişmeyen yapısal stop ile yükseltildi."
            ),
            trade_idea=idea,
            trade_plan_validation=quota_validation,
            setup_quality=(
                SetupQuality.A_PLUS if tier == "STRONG_CONFIRMATION" else SetupQuality.A
            ),
            wait_severity=None,
            waiting_conditions=(),
            invalidation_conditions=(
                "Fiyat yapısal stop seviyesinin ötesinde kapanırsa plan geçersizdir.",
                "Yakın karşıt bölge reddi güçlenirse manuel giriş yapılmamalıdır.",
            ),
            review_context=context,
        )
        safety = assess_signal_safety(promoted_analysis)
        if safety.hard_blockers:
            LOG.info(
                "FORCED_QUOTA_PROMOTION | symbol=%s | direction=%s | result=BLOCK | blockers=%s",
                original.asset, direction,
                ",".join(value.split(":", 1)[0] for value in safety.hard_blockers),
            )
            continue
        context = dict(promoted_analysis.review_context)
        context["signal_safety"] = {
            "passed": safety.passed,
            "blockers": tuple(safety.blockers),
            "hard_blockers": tuple(safety.hard_blockers),
            "soft_flags": tuple(safety.soft_flags),
            "requires_ai_review": True,
            "warnings": tuple(safety.warnings),
            "metrics": dict(safety.metrics),
        }
        promoted_analysis = replace(promoted_analysis, review_context=context)
        item["analysis"] = promoted_analysis
        item["gate_audit"] = {
            **dict(item.get("gate_audit") or {}),
            "min_rr": "PASS",
            "quality": "PASS",
        }
        promoted += 1
        LOG.warning(
            "FORCED_QUOTA_PROMOTION | symbol=%s | direction=%s | result=PROMOTED | "
            "daily_signals=%s | band=%s-%s | target=%s | confidence=%s | quality=%s | "
            "mode=%s | selected_rr=%.2f | bypassed_zone=%s | ai_review=REQUIRED | live_execution=REQUIRED",
            original.asset, direction, daily_count, daily_minimum, daily_maximum, target,
            promoted_analysis.confidence, promoted_analysis.setup_quality.value,
            "FAR_TARGET" if use_farther_target else "CONTROLLED_RR", farther_rr,
            f"{watch.zone_timeframe.value}:{watch.zone_label}" if use_farther_target else "none",
        )
    LOG.info(
        "FORCED_QUOTA_STATUS | band=%s-%s | target=%s | daily_signals=%s | deficit=%s | "
        "eligible=%s | promoted=%s | rejected=%s",
        daily_minimum, daily_maximum, target, daily_count, deficit,
        len(eligible), promoted,
        ",".join(f"{key}:{value}" for key, value in rejected.most_common()) or "none",
    )
    return promoted


def _quota_truthy(value: object) -> bool:
    """Accept the production diagnostic's serialized booleans safely."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "open", "fresh"}
    return value == 1


def _analysis_gate_audit(analysis, first_blocker: str | None) -> dict[str, str]:
    """Use the audit emitted by the real decision path whenever it is available."""
    context = getattr(analysis, "review_context", {})
    recorded = context.get("decision_gate_audit") if isinstance(context, dict) else None
    if isinstance(recorded, dict) and all(
        recorded.get(name) in _FUNNEL_GATE_STATES for name in _FUNNEL_GATE_FIELDS
    ):
        return {name: recorded[name] for name in _FUNNEL_GATE_FIELDS}
    return _candidate_gate_audit(first_blocker)


def _candidate_gate_audit(first_blocker: str | None) -> dict[str, str]:
    """Legacy fallback for synthetic analyses without a runtime decision audit.

    Production analyses use ``decision_gate_audit`` generated inside ``decide``.
    This fallback intentionally mirrors the current return order there so tests
    that construct a bare analysis cannot overstate a later pass count.
    """
    gate_order = (
        ("SESSION_GATE", None),
        ("VOLATILITY_GATE", "volatility"),
        ("EXECUTION_GATE", "execution"),
        ("FRESHNESS_GATE", "execution"),
        ("CONFIRMATION_MISSING", None),
        ("TREND_ALIGNMENT", "trend"),
        ("REGIME_GATE", None),
        ("CONFIRMATION_DATA_UNAVAILABLE", None),
        ("MANIPULATION_REGIME", None),
        ("NO_DIRECTION", "structure"),
        ("STRUCTURE_GATE", "structure"),
        ("PRICE_ACTION_CONTRADICTION", "price_action"),
        ("MACRO_NEWS_CONFLICT", None),
        ("CORRELATION_CONTRADICTION", "correlation"),
        ("CHASE_GATE", None),
        ("TRADE_PLAN", None),
        ("STOP_VALIDATION", "stop"),
        ("TARGET_VALIDATION", "targets"),
        ("MIN_RR", "min_rr"),
        ("EXECUTION_DISTANCE", "execution_distance"),
        ("QUALITY_THRESHOLD", "quality"),
        ("OTHER", None),
    )
    result = {name: "NOT_EVALUATED" for name in _FUNNEL_GATE_FIELDS}
    blocker_index = next(
        (index for index, (blocker, _) in enumerate(gate_order) if blocker == first_blocker),
        None,
    )
    if blocker_index is None:
        return result
    for _, field in gate_order[:blocker_index]:
        if field is not None:
            result[field] = "PASS"
    blocker_field = gate_order[blocker_index][1]
    if blocker_field is not None:
        result[blocker_field] = "BLOCK"
    return result


def _log_signal_funnel(pending, blockers, quality_counts) -> None:
    raw_buy = sum(item.get("raw_direction") == "BUY" for item in pending)
    raw_sell = sum(item.get("raw_direction") == "SELL" for item in pending)
    candidate_items = [
        item for item in pending if item.get("raw_direction") in {"BUY", "SELL"}
    ]
    fields = _FUNNEL_GATE_FIELDS
    audits = []
    for item in candidate_items:
        diagnostic = item.get("diagnostic")
        recorded = item.get("gate_audit")
        audits.append(
            {name: recorded[name] for name in fields}
            if isinstance(recorded, dict) and all(recorded.get(name) in _FUNNEL_GATE_STATES for name in fields)
            else _analysis_gate_audit(
                item["analysis"], diagnostic["blocked_at"] if diagnostic is not None else None,
            )
        )

    def passed(field: str) -> int:
        return sum(audit[field] == "PASS" for audit in audits)

    reached_quality = [
        item for item, audit in zip(candidate_items, audits)
        if audit["quality"] in {"PASS", "BLOCK"}
    ]
    funnel_quality = {
        quality: sum(item["analysis"].setup_quality.value == quality for item in reached_quality)
        for quality in ("A+", "A", "B")
    }
    actionable = sum(
        item["analysis"].decision in {Decision.BUY, Decision.SELL}
        and item["analysis"].setup_quality in {SetupQuality.A, SetupQuality.A_PLUS}
        for item in pending
    )
    LOG.info(
        "SIGNAL_FUNNEL | assets=%s | raw_buy=%s | raw_sell=%s | no_direction=%s | "
        "volatility_pass=%s | execution_pass=%s | trend_pass=%s | "
        "structure_pass=%s | price_action_pass=%s | correlation_pass=%s | "
        "stop_pass=%s | target_pass=%s | rr_pass=%s | execution_distance_pass=%s | "
        "quality_pass=%s | quality_A_plus=%s | "
        "quality_A=%s | quality_B=%s | deterministic_actionable=%s",
        len(pending), raw_buy, raw_sell, blockers.get("NO_DIRECTION", 0),
        passed("volatility"), passed("execution"), passed("trend"),
        passed("structure"), passed("price_action"), passed("correlation"),
        passed("stop"), passed("targets"), passed("min_rr"),
        passed("execution_distance"), passed("quality"),
        funnel_quality["A+"], funnel_quality["A"],
        funnel_quality["B"], actionable,
    )


def _funnel_snapshot(pending, blockers) -> dict[str, int]:
    candidates = [
        item for item in pending if item.get("raw_direction") in {"BUY", "SELL"}
    ]
    audits = []
    for item in candidates:
        recorded = item.get("gate_audit")
        diagnostic = item.get("diagnostic")
        audits.append(
            recorded if isinstance(recorded, dict) else _analysis_gate_audit(
                item["analysis"],
                diagnostic["blocked_at"] if diagnostic is not None else None,
            )
        )

    def passed(field: str) -> int:
        return sum(audit.get(field) == "PASS" for audit in audits)

    return {
        "raw_buy": sum(item.get("raw_direction") == "BUY" for item in pending),
        "raw_sell": sum(item.get("raw_direction") == "SELL" for item in pending),
        "no_direction": int(blockers.get("NO_DIRECTION", 0)),
        "execution_pass": passed("execution"),
        "trend_pass": passed("trend"),
        "structure_pass": passed("structure"),
        "stop_pass": passed("stop"),
        "target_pass": passed("targets"),
        "rr_pass": passed("min_rr"),
        "quality_pass": passed("quality"),
    }


def _near_miss_snapshot(pending, *, limit: int = 3) -> list[dict[str, object]]:
    ranked = []
    quality_rank = {SetupQuality.A_PLUS: 3, SetupQuality.A: 2, SetupQuality.B: 1}
    for item in pending:
        direction = item.get("raw_direction")
        analysis = item["analysis"]
        diagnostic = item.get("diagnostic")
        if direction not in {"BUY", "SELL"} or diagnostic is None:
            continue
        metrics = _trade_plan_distance_metrics(analysis)
        ranked.append((
            -quality_rank.get(analysis.setup_quality, 0), -analysis.confidence,
            analysis.asset,
            {
                "symbol": analysis.asset, "direction": direction,
                "confidence": analysis.confidence,
                "quality": analysis.setup_quality.value,
                "blocker": diagnostic.get("blocked_at", "UNKNOWN"),
                "reason": diagnostic.get("reason", "Neden kaydedilemedi."),
                "actual_rr": metrics["actual_rr"],
                "minimum_rr": metrics["minimum_rr"],
            },
        ))
    return [item[-1] for item in sorted(ranked)[:max(1, limit)]]


def _no_signal_scan_payload(
    pending, blockers, pipeline, counts, unavailable_causes,
) -> dict[str, object]:
    priority_symbols = tuple(
        symbol.strip() for symbol in os.getenv(
            "NO_SIGNAL_REPORT_PRIORITY_SYMBOLS",
            "XAU/USD,XAG/USD,BRENT,WTI,NATGAS,NAS100",
        ).split(",") if symbol.strip()
    )
    by_symbol = {item["profile"].symbol: item for item in pending}
    priority_status: dict[str, object] = {}
    for symbol in priority_symbols:
        item = by_symbol.get(symbol)
        if item is None:
            priority_status[symbol] = {
                "direction": "YOK", "confidence": 0,
                "blocker": "DATA_UNAVAILABLE",
                "reason": unavailable_causes.get(
                    symbol, "Bu taramada analiz kaydı üretilemedi.",
                ),
            }
            continue
        analysis = item["analysis"]
        diagnostic = item.get("diagnostic")
        if item.get('v3_group_result') is not None:
            final = item['v3_group_result']
            from .market_groups import blocker_codes, reason_text
            codes = blocker_codes(final.get('blockers',()))
            blocker = 'PAPER_OPENED' if final.get('paper_opened') else (codes[0] if codes else 'PAPER_WAIT')
            reason = 'TEST/PAPER pozisyonu kaydedildi; broker emri yok.' if final.get('paper_opened') else reason_text(codes)
        elif diagnostic is None:
            blocker = "FINAL_REVIEW_OR_EXECUTION"
            reason = (
                "Teknik aday kapıları geçti; nihai AI/web, canlı yürütme, "
                "performans koruması veya teslimat aşaması BUY/SELL üretmedi."
            )
        else:
            blocker = str(diagnostic.get("blocked_at") or "UNKNOWN")
            reason = str(diagnostic.get("reason") or "Aday filtrede elendi.")
        priority_status[symbol] = {
            "direction": item.get("raw_direction") or "YOK",
            "confidence": analysis.confidence,
            "quality": analysis.setup_quality.value,
            "blocker": blocker, "reason": reason,
        }
    decision_keys = (
        "BUY", "SELL", "WAIT", "NO_TRADE", "DATA_UNAVAILABLE", "ERROR",
        "AI_REJECTED", "AI_NO_OPINION", "AI_REVIEW_UNAVAILABLE",
        "WEB_RESEARCH_UNAVAILABLE", "LIVE_EXECUTION_BLOCKED",
        "LOSS_STREAK_BLOCKED", "CAPITAL_PROTECTION_BLOCKED",
    )
    return {
        "blockers": {name: int(value) for name, value in blockers.items()},
        "funnel": _funnel_snapshot(pending, blockers),
        "pipeline": {name: int(value) for name, value in pipeline.items()},
        "decisions": {name: int(counts.get(name, 0)) for name in decision_keys},
        "priority_symbols": priority_status,
        "near_misses": _near_miss_snapshot(pending),
        "ai_reviews": [
            dict(item["ai_review_audit"])
            for item in pending if isinstance(item.get("ai_review_audit"), dict)
        ],
        "unavailable": dict(unavailable_causes),
    }


_NO_SIGNAL_BLOCKER_LABELS = {
    "TREND_ALIGNMENT": "Zaman dilimleri aynı yönü doğrulamadı",
    "EXECUTION_GATE": "Fiyat/veri tazeliği veya uygulanabilirlik yetersizdi",
    "NO_DIRECTION": "Net BUY/SELL yönü oluşmadı",
    "MIN_RR": "Gerçek ilk hedef minimum risk/getiriyi sağlamadı",
    "STOP_VALIDATION": "Yapısal stop geçersiz veya fazla uzaktı",
    "TARGET_VALIDATION": "Geçerli gerçek hedef bulunamadı",
    "QUALITY_THRESHOLD": "Bağımsız teyit ve kalite yetersizdi",
    "PRICE_ACTION_CONTRADICTION": "Fiyat hareketi aday yönüyle çelişti",
    "CORRELATION_CONTRADICTION": "Korelasyon kanıtı aday yönüyle çelişti",
    "MANIPULATION_REGIME": "Manipülasyon/kararsız rejim güvenli değildi",
    "CONFIRMATION_MISSING": "Yeterli bağımsız teyit oluşmadı",
    "FRESHNESS_GATE": "Tamamlanmış mum verisi güncel değildi",
}


def _render_no_signal_report(summary: dict[str, object]) -> str:
    offset = max(-12, min(14, int(os.getenv(
        "SIGNAL_DAY_TIMEZONE_OFFSET_HOURS", "3",
    ))))
    local_tz = UTC if offset == 0 else timezone(timedelta(hours=offset))
    started = datetime.fromisoformat(str(summary["window_started_at"])).astimezone(local_tz)
    ended = datetime.fromisoformat(str(summary["window_ended_at"])).astimezone(local_tz)
    blockers = summary.get("blockers", {})
    top_blockers = sorted(
        ((str(name), int(value)) for name, value in blockers.items() if int(value) > 0),
        key=lambda item: (-item[1], item[0]),
    )[:5]
    funnel = summary.get("funnel", {})
    pipeline = summary.get("pipeline", {})
    lines = [
        "📊 4 SAATLİK SİNYAL YOK RAPORU",
        f"Dönem: {started:%d.%m %H:%M} – {ended:%d.%m %H:%M}",
        f"Tarama: {summary.get('scan_count', 0)} kez × {summary.get('assets', 0)} enstrüman "
        f"= {summary.get('instrument_evaluations', 0)} değerlendirme",
        (f"PAPER açılan: {int(pipeline.get('paper_opened',0))} | Telegram PAPER gönderimi: {int(pipeline.get('paper_telegram_sent',0))}"
         if 'paper_opened' in pipeline else "Gönderilen gerçek BUY/SELL: 0"),
        "",
        "NEDEN SİNYAL YOK?",
    ]
    if top_blockers:
        lines.extend(
            f"• {_NO_SIGNAL_BLOCKER_LABELS.get(name, name.replace('_', ' ').title())}: {count}"
            for name, count in top_blockers
        )
    else:
        lines.append("• Kaydedilmiş belirleyici hard-block yok; nihai inceleme/teslimat aşaması sinyal üretmedi.")
    lines.extend([
        "",
        "SİNYAL HUNİSİ",
        f"• Ham yön: BUY {int(funnel.get('raw_buy', 0))} / SELL {int(funnel.get('raw_sell', 0))}",
        f"• Trend geçen: {int(funnel.get('trend_pass', 0))} | Yapı geçen: {int(funnel.get('structure_pass', 0))}",
        f"• Stop geçen: {int(funnel.get('stop_pass', 0))} | Hedef geçen: {int(funnel.get('target_pass', 0))}",
        f"• RR geçen: {int(funnel.get('rr_pass', 0))} | Kalite geçen: {int(funnel.get('quality_pass', 0))}",
        f"• AI/web incelemeye seçilen: {int(pipeline.get('ai_selected', 0))} | "
        f"AI onay: {int(pipeline.get('trade_ai_approved', 0))}",
        "",
        "ÖNCELİKLİ PİYASALARIN SON DURUMU",
    ])
    for symbol, detail in (summary.get("priority_symbols", {}) or {}).items():
        if not isinstance(detail, dict):
            continue
        lines.append(
            f"• {symbol}: {detail.get('direction', 'YOK')} %{detail.get('confidence', 0)} — "
            f"{detail.get('blocker', 'UNKNOWN')}: {detail.get('reason', 'Neden yok.')}"
        )
    near_misses = summary.get("near_misses", [])
    if isinstance(near_misses, list) and near_misses:
        lines.extend(["", "EN YAKIN ADAYLAR"])
        for miss in near_misses[:3]:
            if not isinstance(miss, dict):
                continue
            rr = miss.get("actual_rr", "unknown")
            required = miss.get("minimum_rr", "unknown")
            lines.append(
                f"• {miss.get('symbol')} {miss.get('direction')} %{miss.get('confidence')} "
                f"({miss.get('quality')}) — {miss.get('blocker')} | RR {rr}/{required}"
            )
    ai_reviews = summary.get("ai_reviews", [])
    if isinstance(ai_reviews, list) and ai_reviews:
        lines.extend(["", "AI/WEB İNCELEME DETAYI"])
        for audit in ai_reviews[:8]:
            if not isinstance(audit, dict):
                continue
            occurrence = int(audit.get("occurrences", 1))
            repeated = f" ×{occurrence}" if occurrence > 1 else ""
            lines.append(
                f"• {audit.get('symbol')} {audit.get('direction')} "
                f"%{audit.get('candidate_confidence')} ({audit.get('quality')}){repeated}"
            )
            lines.append(
                f"  Web: {audit.get('web_status', 'NOT_RUN')} / "
                f"{audit.get('web_bias', 'UNKNOWN')} %{audit.get('web_confidence', 0)} — "
                f"{_report_text(audit.get('web_summary'), 140)}"
            )
            lines.append(
                f"  AI: {audit.get('ai_verdict', 'NOT_RUN')} "
                f"%{audit.get('ai_confidence', 0)} | Son kapı: "
                f"{audit.get('final_blocker', 'UNKNOWN')} — "
                f"{_report_text(audit.get('ai_reason'), 220)}"
            )
    lines.extend([
        "",
        "SONUÇ",
        "Bot kota doldurmak için rastgele işlem üretmedi. Bir sonraki sinyal ancak bütün zorunlu teknik, RR, AI/web ve yürütme kontrolleri birlikte geçerse gönderilecek.",
    ])
    if 'paper_opened' in pipeline:
        lines[0]="📊 PAPER / DEMO SİNYAL DURUMU"
        lines=[line for line in lines if "AI/web incelemeye seçilen:" not in line]
        lines[-1]="Yeni PAPER girişi strateji, ajan, maliyet ve portföy kontrolleri geçince kaydedilir. /nedenyok güncel engelleri ve gerçek PAPER gönderimlerini gösterir."
    return "\n".join(lines)


def _report_text(value: object, limit: int) -> str:
    normalized = " ".join(str(value or "Bilgi yok.").split())
    return normalized if len(normalized) <= limit else normalized[:limit - 1].rstrip() + "…"


def _maybe_send_no_signal_report(memory, now: datetime) -> bool:
    if os.getenv("NO_SIGNAL_REPORT_ENABLED", "true").lower() != "true":
        return False
    try:
        interval = float(os.getenv("NO_SIGNAL_REPORT_INTERVAL_HOURS", "4"))
    except ValueError:
        interval = 4.0
    summary = memory.prepare_no_signal_report(now, interval_hours=interval)
    if summary is None:
        return False
    delivered = _notify(
        _render_no_signal_report(summary), symbol="SYSTEM/NO_SIGNAL",
        decision="DIAGNOSTIC", confidence=0,
    )
    if delivered:
        memory.mark_no_signal_report_sent(now)
        LOG.info(
            "NO_SIGNAL_REPORT_SENT | interval_hours=%s | scans=%s | assets=%s",
            interval, summary.get("scan_count"), summary.get("assets"),
        )
    else:
        LOG.warning(
            "NO_SIGNAL_REPORT_DELIVERY_FAILED | interval_hours=%s | action=RETRY_NEXT_SCAN",
            interval,
        )
    return delivered


def _log_signal_gate_audit(analysis, direction, diagnostic, audit, execution) -> None:
    """Emit the inputs and outcomes of gates reached by the real decision path."""

    requirements = {
        "volatility": "data_anomaly=false",
        "execution": "fresh=true,market_executable=true,spread!=unacceptable,score>=35",
        "trend": "neutral!=opposite,approved_strict_or_pullback_path",
        "structure": "structure_matches_candidate",
        "price_action": "no_strong_directional_contradiction",
        "correlation": "no_strong_directional_contradiction",
        "stop": "structurally_valid_stop",
        "targets": "real_structural_target",
        "min_rr": "configured_minimum_rr_unchanged",
        "execution_distance": "configured_minimum_distance_unchanged",
        "quality": "NORMAL_CONFIRMATION_or_STRONG_CONFIRMATION",
    }
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    validation = analysis.trade_plan_validation
    primary_rr = _primary_target_rr(validation)
    actuals = {
        "execution": (
            f"score={execution.score},fresh={str(execution.data_is_fresh).lower()},"
            f"spread={execution.spread_state.value},market_open={execution.market_open},"
            f"tier={context.get('execution_tier', 'unknown')}"
        ),
        "trend": (
            f"path={context.get('trend_path', 'unknown')},"
            f"alignment={context.get('trend_alignment_score', 'unknown')},"
            f"dominant_weight={context.get('trend_dominant_weight', 'unknown')},"
            f"opposing_weight={context.get('trend_opposing_weight', 'unknown')}"
        ),
        "price_action": (
            f"supporting={context.get('price_action_supporting', 'unknown')},"
            f"opposing={context.get('price_action_opposing', 'unknown')},"
            f"contradiction={context.get('price_action_contradiction', False)}"
        ),
        "correlation": (
            f"direction={context.get('correlation_direction', 'neutral')},"
            f"score={context.get('correlation_score', 0)}"
        ),
        # The configured minimum applies to TP1. Using max(TP1..TP3) here
        # overstated the real gate (for example 3.62 while TP1 was 1.56).
        "min_rr": f"actual={primary_rr:.2f}",
        "quality": (
            f"tier={context.get('confirmation_tier', 'unknown')},"
            f"confirmations={context.get('confirmation_count', 'unknown')},"
            f"contradictions={context.get('confirmation_contradictions', 'unknown')}"
        ),
    }
    for gate, result in audit.items():
        if result == "NOT_EVALUATED":
            continue
        reason = diagnostic["reason"] if result == "BLOCK" else "GATE_PASSED"
        LOG.info(
            "SIGNAL_GATE_AUDIT | symbol=%s | direction=%s | gate=%s | "
            "input=%s | required=%s | actual=%s | result=%s | reason=%s",
            analysis.asset, direction, gate.upper(),
            _safe_log_value(actuals.get(gate, "decision_pipeline_evidence")),
            requirements.get(gate, "existing_rule_unchanged"),
            _safe_log_value(actuals.get(gate, result)), result,
            _safe_log_value(reason),
        )
    LOG.info(
        "REGIME_GATE_AUDIT | symbol=%s | direction=%s | regime=%s | adx=%s | "
        "volatility_state=%s | structure_state=%s | confirmation_tier=%s | "
        "hard_block_condition=%s | actual=%s | result=%s | reason=%s",
        analysis.asset, direction,
        context.get("regime_gate_regime", getattr(analysis.regime, "value", analysis.regime)),
        context.get("regime_gate_adx", "unavailable"),
        context.get("regime_gate_volatility_state", "unavailable"),
        context.get("regime_gate_structure_state", "unavailable"),
        context.get("regime_gate_confirmation_tier", "CONFIRMATION_DATA_UNAVAILABLE"),
        context.get("regime_gate_hard_block_condition", "MANIPULATION_OR_UNKNOWN_REGIME"),
        context.get("regime_gate_actual", getattr(analysis.regime, "value", analysis.regime)),
        context.get("regime_gate_result", "BLOCK"),
        _safe_log_value(context.get("regime_gate_reason", "REGIME_AUDIT_UNAVAILABLE")),
    )
    tier = str(context.get("confirmation_tier") or "CONFIRMATION_DATA_UNAVAILABLE")
    positive = int(context.get("confirmation_count") or 0)
    negative = int(context.get("confirmation_contradictions") or 0)
    signals = tuple(context.get("confirmation_signals") or ())
    available = bool(context.get("confirmation_data_available", False))
    confirmation_reason = str(
        context.get("confirmation_reason") or "REQUIRED_DIRECTIONAL_EVIDENCE_UNAVAILABLE"
    )
    confirmation_passed = tier in {
        "NORMAL_CONFIRMATION", "STRONG_CONFIRMATION",
    }
    LOG.info(
        "CONFIRMATION_EVIDENCE | symbol=%s | direction=%s | tier=%s | "
        "positive_count=%s | negative_count=%s | signals=%s | "
        "contradictions=%s | data_available=%s | reason=%s",
        analysis.asset, direction, tier, positive, negative,
        ",".join(map(str, signals)) or "none",
        ",".join(
            str(item) for item in signals if "CONTRADICTION" in str(item) or "CONFLICT" in str(item)
        ) or "none",
        str(available).lower(), _safe_log_value(confirmation_reason),
    )
    LOG.info(
        "SIGNAL_GATE_AUDIT | symbol=%s | direction=%s | gate=CONFIRMATION | "
        "input=tier=%s,confirmations=%s,contradictions=%s | "
        "required=NORMAL_CONFIRMATION_or_STRONG_CONFIRMATION | actual=%s | "
        "result=%s | reason=%s",
        analysis.asset, direction, tier, positive, negative, tier,
        "PASS" if confirmation_passed else "BLOCK",
        _safe_log_value(confirmation_reason),
    )


def _log_signal_starvation_audit(pending, blockers) -> None:
    """Summarize hard blocks separately from non-vetoing soft penalties."""

    candidates = [
        item for item in pending if item.get("raw_direction") in {"BUY", "SELL"}
    ]
    audits = [item.get("gate_audit", {}) for item in candidates]
    soft_counts: Counter[str] = Counter()
    for item in candidates:
        context = item["analysis"].review_context
        if isinstance(context, dict):
            soft_counts.update(context.get("decision_soft_penalties", ()))
    hard_blocked = sum(
        any(value == "BLOCK" for value in audit.values())
        or item["analysis"].wait_severity == WaitSeverity.HARD_BLOCK
        for item, audit in zip(candidates, audits) if isinstance(audit, dict)
    )
    reached_trade_plan = sum(
        any(audit.get(field) in {"PASS", "BLOCK"} for field in ("stop", "targets", "min_rr"))
        for audit in audits if isinstance(audit, dict)
    )
    reached_rr = sum(
        audit.get("min_rr") in {"PASS", "BLOCK"}
        for audit in audits if isinstance(audit, dict)
    )
    reached_quality = sum(
        audit.get("quality") in {"PASS", "BLOCK"}
        for audit in audits if isinstance(audit, dict)
    )
    actionable = sum(
        item["analysis"].decision in {Decision.BUY, Decision.SELL}
        and item["analysis"].setup_quality in {SetupQuality.A, SetupQuality.A_PLUS}
        for item in candidates
    )
    LOG.info(
        "SIGNAL_STARVATION_AUDIT | raw_directional=%s | hard_blocked=%s | "
        "soft_penalized=%s | reached_trade_plan=%s | reached_rr=%s | "
        "reached_quality=%s | actionable=%s",
        len(candidates), hard_blocked,
        sum(bool(
            isinstance(item["analysis"].review_context, dict)
            and item["analysis"].review_context.get("decision_soft_penalties")
        ) for item in candidates),
        reached_trade_plan, reached_rr, reached_quality, actionable,
    )
    LOG.info("TOP_HARD_BLOCKERS | %s", _top_blockers(blockers))
    LOG.info(
        "TOP_SOFT_PENALTIES | %s",
        ",".join(f"{name}:{count}" for name, count in soft_counts.most_common(5)) or "none",
    )


def _log_near_misses(pending) -> None:
    candidates = []
    quality_rank = {SetupQuality.A_PLUS: 3, SetupQuality.A: 2, SetupQuality.B: 1}
    for item in pending:
        direction = item.get("raw_direction")
        analysis = item["analysis"]
        diagnostic = item.get("diagnostic")
        if direction not in {"BUY", "SELL"} or diagnostic is None:
            continue
        validation = analysis.trade_plan_validation
        actual_rr = _primary_target_rr(validation, require_valid=True)
        candidates.append((
            -quality_rank.get(analysis.setup_quality, 0),
            -analysis.confidence, -actual_rr, analysis.asset, item,
        ))
    for rank, candidate in enumerate(sorted(candidates)[:5], start=1):
        item = candidate[-1]
        analysis = item["analysis"]
        diagnostic = item["diagnostic"]
        LOG.info(
            "SIGNAL_NEAR_MISS | rank=%s | symbol=%s | direction=%s | "
            "confidence=%s | quality=%s | first_blocker=%s | failed_gate_count=%s | "
            "stop_distance_pips=%s | stop_distance_points=%s | stop_distance_atr=%s | "
            "tp1_distance_pips=%s | tp1_distance_points=%s | tp1_distance_atr=%s | "
            "minimum_rr=%s | actual_rr=%s",
            rank, analysis.asset, item["raw_direction"], analysis.confidence,
            analysis.setup_quality.value, diagnostic["blocked_at"], 1,
            *_near_miss_distance_values(analysis),
        )


def _trade_plan_distance_metrics(analysis) -> dict[str, object]:
    validation = analysis.trade_plan_validation
    if validation is None or validation.stop_distance <= 0:
        return {
            "unit": "unknown", "stop_distance": "unknown",
            "stop_distance_atr": "unknown", "tp1_distance": "unknown",
            "tp1_distance_atr": "unknown", "minimum_rr": "unknown",
            "actual_rr": "unknown",
        }
    try:
        unit_size, unit = instrument_distance_unit(analysis.asset)
    except ValueError:
        unit_size, unit = 1.0, "puan"
    actual_rr = (
        float(validation.tp_rr_values[0])
        if validation.tp_rr_values else None
    )
    tp1_distance = (
        actual_rr * validation.stop_distance if actual_rr is not None else None
    )
    tp1_atr = (
        tp1_distance / validation.setup_atr
        if tp1_distance is not None and validation.setup_atr > 0 else None
    )
    return {
        "unit": unit,
        "stop_distance": round(validation.stop_distance / unit_size, 2),
        "stop_distance_atr": round(validation.stop_atr_multiple, 2),
        "tp1_distance": round(tp1_distance / unit_size, 2) if tp1_distance is not None else "unknown",
        "tp1_distance_atr": round(tp1_atr, 2) if tp1_atr is not None else "unknown",
        "minimum_rr": round(validation.minimum_rr, 2),
        "actual_rr": round(actual_rr, 2) if actual_rr is not None else "unknown",
    }


def _primary_target_rr(validation, *, require_valid: bool = False) -> float:
    """Return the RR of the published first target, never the farthest TP."""

    if validation is None or require_valid and not validation.is_valid:
        return 0.0
    values = tuple(validation.tp_rr_values or ())
    return float(values[0]) if values else 0.0


def _near_miss_distance_values(analysis) -> tuple[object, ...]:
    metrics = _trade_plan_distance_metrics(analysis)
    stop_pips = metrics["stop_distance"] if metrics["unit"] == "pip" else "unknown"
    stop_points = metrics["stop_distance"] if metrics["unit"] == "puan" else "unknown"
    tp1_pips = metrics["tp1_distance"] if metrics["unit"] == "pip" else "unknown"
    tp1_points = metrics["tp1_distance"] if metrics["unit"] == "puan" else "unknown"
    return (
        stop_pips, stop_points, metrics["stop_distance_atr"],
        tp1_pips, tp1_points, metrics["tp1_distance_atr"],
        metrics["minimum_rr"], metrics["actual_rr"],
    )


def _top_blockers(blockers: dict[str, int]) -> str:
    ranked = sorted(
        ((name, count) for name, count in blockers.items() if count),
        key=lambda item: (-item[1], item[0]),
    )[:3]
    return "current_scan[" + ",".join(f"{name}:{count}" for name, count in ranked) + "]"


def _sleep(reason: str, seconds: float) -> None:
    LOG.info("SLEEP | reason=%s | seconds=%s", reason, seconds)
    time.sleep(seconds)


def _log_openai_usage(
    database_path: Path, scan_started_at: datetime, news_metrics,
    trade_metrics: dict[str, object], web_metrics: dict[str, object],
    *, instance_id: str | None = None, scan_id: int | None = None,
    gateway: OpenAIGateway | None = None,
) -> None:
    news_calls = int(news_metrics.openai_calls)
    trade_calls = int(trade_metrics.get("openai_calls", 0) or 0)
    web_calls = int(web_metrics.get("search_calls", 0) or 0)
    usage = combine_usage((
        token_usage_from_metrics({
            "input_tokens": news_metrics.input_tokens,
            "cached_input_tokens": news_metrics.cached_input_tokens,
            "output_tokens": news_metrics.output_tokens,
        }, calls=news_calls),
        token_usage_from_metrics(trade_metrics, calls=trade_calls),
        token_usage_from_metrics(web_metrics, calls=web_calls),
    ))
    LOG.info(
        "OPENAI_USAGE | news_calls=%s | news_articles_analyzed=%s | "
        "news_cache_hits=%s | trade_ai_calls=%s | web_research_calls=%s | "
        "input_tokens=%s | cached_input_tokens=%s | output_tokens=%s | instance_id=%s | scan_id=%s",
        news_calls, news_metrics.articles_analyzed, news_metrics.cache_hits,
        trade_calls, web_calls, log_token_value(usage.input_tokens),
        log_token_value(usage.cached_input_tokens),
        log_token_value(usage.output_tokens),
        instance_id or _RUNTIME_INSTANCE_ID, scan_id if scan_id is not None else "unavailable",
    )
    daily = OpenAIUsageStore(database_path).record(
        scan_started_at.date(), news_calls=news_calls,
        trade_ai_calls=trade_calls, web_research_calls=web_calls, usage=usage,
    )
    LOG.info(
        "OPENAI_USAGE_DAILY | date=%s | news_calls=%s | trade_ai_calls=%s | "
        "web_research_calls=%s | input_tokens=%s | cached_input_tokens=%s | "
        "output_tokens=%s",
        daily.day, daily.news_calls, daily.trade_ai_calls,
        daily.web_research_calls, log_token_value(daily.input_tokens),
        log_token_value(daily.cached_input_tokens),
        log_token_value(daily.output_tokens),
    )
    if gateway is not None:
        model_usage = gateway.model_usage()
        configured_models = (
            os.getenv("NEWS_AI_MODEL", os.getenv("OPENAI_NEWS_MODEL", "gpt-5-mini")),
            os.getenv("OPENAI_WEB_RESEARCH_MODEL", "gpt-5-mini"),
            os.getenv("OPENAI_TRADE_REVIEW_MODEL", "gpt-5"),
        )
        for model in dict.fromkeys((*configured_models, *model_usage.keys())):
            values = model_usage.get(model, {
                "calls": 0, "input_tokens": 0,
                "cached_input_tokens": 0, "output_tokens": 0,
            })
            LOG.info(
                "OPENAI_MODEL_USAGE | model=%s | calls=%s | input_tokens=%s | "
                "cached_input_tokens=%s | output_tokens=%s",
                model, values["calls"], log_token_value(values["input_tokens"]),
                log_token_value(values["cached_input_tokens"]),
                log_token_value(values["output_tokens"]),
            )
        budget = gateway.budget_status()
        LOG.info(
            "OPENAI_BUDGET_STATUS | date=%s | calls_used=%s | calls_limit=%s | "
            "input_tokens_used=%s | input_tokens_limit=%s | output_tokens_used=%s | "
            "output_tokens_limit=%s",
            budget.day, budget.calls_used, budget.calls_limit,
            budget.input_tokens_used, budget.input_tokens_limit,
            budget.output_tokens_used, budget.output_tokens_limit,
        )


def _m5_expected_boundary(now: datetime) -> datetime:
    """Return the opening timestamp of the latest completed UTC M5 bar."""
    now = now.astimezone(UTC)
    boundary = (int(now.timestamp()) // 300) * 300
    return datetime.fromtimestamp(boundary - 300, tz=UTC)


def _pre_analysis_m5_check(
    provider, symbols, initial_expected: datetime, now: datetime,
    *, instance_id: str | None = None, scan_id: int | None = None,
):
    current_expected = _m5_expected_boundary(now)
    new_candle_closed = current_expected > initial_expected
    refresh_required = new_candle_closed
    LOG.info(
        "M5_PRE_ANALYSIS_CHECK | initial_expected=%s | current_expected=%s | "
        "new_candle_closed=%s | refresh_required=%s | instance_id=%s | scan_id=%s",
        initial_expected.isoformat(), current_expected.isoformat(),
        str(new_candle_closed).lower(), str(refresh_required).lower(),
        instance_id or _RUNTIME_INSTANCE_ID, scan_id if scan_id is not None else "unavailable",
    )
    if not refresh_required:
        return {"requested": (), "updated": (), "failed": ()}
    started = time.monotonic()
    if hasattr(provider, "refresh_m5"):
        result = provider.refresh_m5(symbols, current_expected)
    else:
        result = {"requested": (), "updated": (), "failed": tuple(symbols)}
    LOG.info(
        "M5_PRE_ANALYSIS_REFRESH | symbols_requested=%s | symbols_updated=%s | "
        "symbols_failed=%s | seconds=%.4f",
        len(result["requested"]), len(result["updated"]), len(result["failed"]),
        time.monotonic() - started,
    )
    return result


def _scheduled_scan_wait(interval_seconds, elapsed_seconds, now):
    """After the first scan, sample completed M5 bars at a stable UTC boundary."""
    if (os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED","false").lower()=="true"
            and float(interval_seconds)==300):
        stamp=now.timestamp()
        next_start=(int((stamp-15)//300)+1)*300+15
        return max(0.0,next_start-stamp)
    return _next_scan_wait(interval_seconds,elapsed_seconds)


def _next_scan_wait(interval_seconds: float, elapsed_seconds: float) -> float:
    return max(0.0, float(interval_seconds) - max(0.0, float(elapsed_seconds)))


def _ai_block_code(review, *, required: bool) -> str | None:
    if review.verdict == TradeAIVerdict.REJECT:
        return "AI_REJECTED"
    if required and not review.available:
        return "AI_REVIEW_UNAVAILABLE"
    if required and review.verdict == TradeAIVerdict.NO_OPINION:
        return "AI_NO_OPINION"
    if review.verdict == TradeAIVerdict.APPROVE:
        try:
            configured_minimum = int(os.getenv("AI_TRADE_REVIEW_MIN_CONFIDENCE", "60"))
        except ValueError:
            configured_minimum = 60
        minimum_confidence = max(0, min(100, configured_minimum))
        timing = str(getattr(review, "timing", "ENTER_NOW")).upper()
        balance = str(getattr(review, "evidence_balance", "SUPPORTS")).upper()
        web = getattr(review, "web_research", None)
        try:
            web_confidence_floor = int(os.getenv("AI_WEB_CONTRADICTION_MIN_CONFIDENCE", "60"))
        except ValueError:
            web_confidence_floor = 60
        web_contradiction = bool(
            web is not None
            and web.overall_web_bias == TradeWebBias.CONTRADICTS
            and int(getattr(web, "confidence", 0)) >= web_confidence_floor
        )
        material_failure = any((
            review.confidence < minimum_confidence,
            not review.levels_plausible,
            not review.risk_acceptable,
            not bool(getattr(review, "data_quality_acceptable", True)),
            not bool(getattr(review, "event_risk_acceptable", True)),
            not bool(getattr(review, "correlation_consistent", True)),
            not bool(getattr(review, "session_execution_acceptable", True)),
            timing != "ENTER_NOW",
            balance in {"CONTRADICTS", "INSUFFICIENT"},
            balance == "MIXED" and review.confidence < max(70, minimum_confidence),
            web_contradiction,
        ))
        if material_failure:
            return "AI_REJECTED"
    return None


def _provider_name_for_diagnostic(provider, symbol: str) -> str:
    try:
        if hasattr(provider, "effective_provider_name"):
            return str(provider.effective_provider_name(symbol))
        return str(provider.provider_name(symbol)) if hasattr(provider, "provider_name") else ""
    except Exception:
        return ""


def _candidate_diagnostic(
    analysis, *, raw_direction: str | None, execution, provider_name: str,
    freshness: dict[str, object] | None = None,
):
    """Describe an existing non-actionable result without changing that result."""
    if analysis.decision in {Decision.BUY, Decision.SELL} and analysis.setup_quality in {
        SetupQuality.A, SetupQuality.A_PLUS,
    }:
        return None
    blocked_at = _candidate_blocker(analysis)
    reason = _candidate_reason(analysis)
    freshness = freshness or {}
    # Execution tradability is authoritative for the candidate trace whenever
    # the broker/router resolved it. Freshness market_open describes the
    # analytical candle/session and can disagree with broker DLG state (for
    # example Brent EDIT vs fresh Yahoo candles).
    market_open = getattr(execution, "market_open", None)
    if market_open is None:
        market_open = freshness.get("market_open")
    central_fresh = freshness.get("data_fresh")
    data_fresh = (
        bool(central_fresh) if central_fresh is not None
        else bool(getattr(execution, "data_is_fresh", False))
    ) and blocked_at != "FRESHNESS_GATE"
    return {
        "symbol": analysis.asset,
        "raw_direction": raw_direction or "NONE",
        "confidence": analysis.confidence,
        "quality": analysis.setup_quality.value,
        "blocked_at": blocked_at,
        "reason": _safe_log_value(reason),
        "provider": provider_name or getattr(execution, "provider", None) or "unknown",
        "reference_provider": getattr(execution, "provider", None) or "unknown",
        "market_open": "unknown" if market_open is None else str(bool(market_open)).lower(),
        "data_fresh": str(data_fresh).lower(),
        "latest_candle": _metadata_log_value(freshness.get("latest_candle_timestamp")),
        "expected_latest_completed_candle": _metadata_log_value(freshness.get("expected_latest_completed_candle")),
        "candle_age_seconds": _metadata_log_value(freshness.get("candle_age_seconds")),
        "freshness_limit_seconds": _metadata_log_value(freshness.get("freshness_limit_seconds")),
        "cache_used": str(bool(freshness.get("cache_used", False))).lower(),
        "refresh_attempted": str(bool(freshness.get("refresh_attempted", False))).lower(),
        "refresh_result": str(freshness.get("refresh_result") or "UNKNOWN"),
    }


def _evaluate_snapshot_freshness(
    provider, symbol, snapshot, refresh_seconds, now: datetime,
) -> dict[str, object]:
    evaluations: dict[Timeframe, FreshnessEvaluation] = {}
    metadata_by_timeframe: dict[Timeframe, dict[str, object]] = {}
    ordered = (Timeframe.M5, Timeframe.M15, Timeframe.H1)
    for timeframe in ordered:
        metadata: dict[str, object] = {}
        limit = analysis_history_limit(provider, symbol, timeframe)
        if hasattr(provider, "freshness_metadata"):
            try:
                metadata = dict(provider.freshness_metadata(
                    symbol, timeframe, limit,
                    freshness_limit_seconds=refresh_seconds.get(timeframe),
                ))
            except Exception:
                metadata = {}
        latest = (
            snapshot.get(timeframe).latest.timestamp
            if timeframe in snapshot.series else None
        )
        authoritative = metadata.get("authoritative_data_fresh")
        if authoritative is None:
            evaluation = evaluate_freshness(
                latest,
                metadata.get("expected_latest_completed_candle"),
                refresh_seconds.get(timeframe),
                metadata.get("market_open"),
                str(metadata.get("refresh_result") or "NOT_NEEDED"),
                bool(metadata.get("cache_used", False)),
                now=now,
                require_expected_match=bool(metadata.get("require_expected_match", False)),
            )
        else:
            authoritative_age = metadata.get("candle_age_seconds")
            age = (
                float(authoritative_age)
                if isinstance(authoritative_age, (int, float))
                else None if latest is None
                else max(0.0, (now - latest).total_seconds())
            )
            evaluation = FreshnessEvaluation(
                bool(authoritative), latest,
                metadata.get("expected_latest_completed_candle"), age,
                refresh_seconds.get(timeframe), metadata.get("market_open"),
                bool(metadata.get("cache_used", False)),
                str(metadata.get("refresh_result") or "NOT_NEEDED"),
                str(metadata.get("freshness_reason") or "PROVIDER_FRESHNESS"),
            )
        evaluations[timeframe] = evaluation
        metadata_by_timeframe[timeframe] = {**metadata, **evaluation.metadata()}
    # M5/M15 are the execution truth for the scalp engine.  H1 is context for
    # IG cash indices, and may be temporarily stale while the audited M5/M15
    # stream remains current (notably after a deploy/session boundary).  Do
    # not let stale context impersonate stale execution data.
    h1_context_optional = bool(
        symbol in IG_INDEX_INTRADAY_ASSETS
        and os.getenv("INDEX_H1_CONTEXT_OPTIONAL", "true").lower() == "true"
    )
    required_freshness = (Timeframe.M5, Timeframe.M15) if h1_context_optional else ordered
    data_fresh = all(evaluations[item].data_fresh for item in required_freshness)
    reference_timeframe = next(
        (item for item in required_freshness if not evaluations[item].data_fresh),
        Timeframe.M5,
    )
    if h1_context_optional and not evaluations[Timeframe.H1].data_fresh:
        LOG.info(
            "INDEX_H1_CONTEXT_OPTIONAL | symbol=%s | action=IGNORE_H1_FOR_EXECUTION_FRESHNESS | "
            "m5_fresh=%s | m15_fresh=%s | h1_fresh=false",
            symbol, str(evaluations[Timeframe.M5].data_fresh).lower(),
            str(evaluations[Timeframe.M15].data_fresh).lower(),
        )
    reference = dict(metadata_by_timeframe[reference_timeframe])
    reference["data_fresh"] = data_fresh
    reference["timeframe"] = reference_timeframe.value
    return {
        "data_fresh": data_fresh,
        "evaluations": evaluations,
        "reference": reference,
    }


def _execution_with_freshness(execution, freshness: dict[str, object]):
    """Bind execution to the same freshness/session truth used by telemetry."""
    market_open = getattr(execution, "market_open", None)
    if market_open is None:
        reference = freshness.get("reference", {})
        if isinstance(reference, dict):
            market_open = reference.get("market_open")
    return replace(
        execution,
        data_is_fresh=bool(freshness["data_fresh"]),
        market_open=market_open,
    )


def _freshness_diagnostic(
    provider, symbol, snapshot, refresh_seconds,
    snapshot_freshness: dict[str, object] | None = None,
) -> dict[str, object]:
    if snapshot_freshness is not None:
        return dict(snapshot_freshness["reference"])
    combined = _evaluate_snapshot_freshness(
        provider, symbol, snapshot, refresh_seconds, datetime.now(UTC),
    )
    return dict(combined["reference"])


def _metadata_log_value(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, float):
        return f"{value:.0f}"
    return "unknown" if value is None else str(value)


def _candidate_raw_direction(analysis) -> str | None:
    if analysis.decision in {Decision.BUY, Decision.SELL}:
        return analysis.decision.value
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    trends = context.get("timeframe_trends")
    structure = context.get("market_structure")
    if not isinstance(trends, dict) or not isinstance(structure, dict):
        return None
    context_structure = structure.get("context", structure)
    bias = _enum_text(context_structure.get("bias")) if isinstance(context_structure, dict) else ""
    directions = {
        timeframe: _trend_value(trends.get(timeframe))
        for timeframe in ("1w", "1d", "4h", "1h", "15m", "5m")
    }
    primary = directions["1h"]
    matching = sum(directions[item] == primary for item in ("15m", "5m"))
    opposing = sum(
        directions[item] in {"bullish", "bearish"} and directions[item] != primary
        for item in ("15m", "5m")
    )
    intraday = primary if primary in {"bullish", "bearish"} and matching >= 1 and opposing <= 1 else None
    weights = {"1w": 25, "1d": 25, "4h": 20, "1h": 15, "15m": 10, "5m": 5}
    bullish = sum(weights[item] for item, value in directions.items() if value == "bullish")
    bearish = sum(weights[item] for item, value in directions.items() if value == "bearish")
    dominant = "bullish" if bullish >= bearish and bullish else "bearish" if bearish else None
    candidate = intraday or dominant
    if candidate == "bullish" and bias == "bullish":
        return "BUY"
    if candidate == "bearish" and bias == "bearish":
        return "SELL"
    return None


def _trend_value(value) -> str:
    if isinstance(value, dict):
        value = value.get("direction")
    return _enum_text(value)


def _trend_path_diagnostic(analysis, candidate: str | None) -> dict[str, object] | None:
    if candidate not in {"BUY", "SELL"}:
        return None
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    trends = context.get("timeframe_trends")
    if not isinstance(trends, dict):
        return None
    keys = {
        Timeframe.WEEKLY: "1w", Timeframe.DAILY: "1d", Timeframe.H4: "4h",
        Timeframe.H1: "1h", Timeframe.M15: "15m", Timeframe.M5: "5m",
    }
    directions: dict[Timeframe, TrendDirection] = {}
    for timeframe, key in keys.items():
        raw = _trend_value(trends.get(key))
        try:
            directions[timeframe] = TrendDirection(raw)
        except ValueError:
            directions[timeframe] = TrendDirection.INSUFFICIENT_DATA
    candidate_direction = (
        TrendDirection.BULLISH if candidate == "BUY" else TrendDirection.BEARISH
    )
    assessment = assess_trend_path_directions(directions, candidate_direction)

    def display(timeframe: Timeframe) -> str:
        return directions[timeframe].value.upper()

    return {
        "symbol": analysis.asset, "candidate": candidate,
        "path": assessment.path.value,
        "alignment_score": assessment.alignment_score,
        "dominant_weight": assessment.dominant_weight,
        "opposing_weight": assessment.opposing_weight,
        "M5": display(Timeframe.M5), "M15": display(Timeframe.M15),
        "H1": display(Timeframe.H1), "H4": display(Timeframe.H4),
        "D1": display(Timeframe.DAILY), "W1": display(Timeframe.WEEKLY),
        "reason": assessment.reason,
    }


def _trend_trace_diagnostic(analysis, candidate: str) -> dict[str, object] | None:
    """Expose existing trend evidence without participating in the decision."""
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    trends = context.get("timeframe_trends")
    if not isinstance(trends, dict):
        return None
    directions = {
        timeframe: _trend_value(trends.get(timeframe))
        for timeframe in ("1w", "1d", "4h", "1h", "15m", "5m")
    }
    weights = {"1w": 25, "1d": 25, "4h": 20, "1h": 15, "15m": 10, "5m": 5}
    bullish = sum(weights[item] for item, value in directions.items() if value == "bullish")
    bearish = sum(weights[item] for item, value in directions.items() if value == "bearish")
    total = bullish + bearish
    score = round(max(bullish, bearish) / total * 100) if total else 0
    if bullish and bearish:
        state = "MIXED"
    elif bullish:
        state = "ALIGNED_BULLISH"
    elif bearish:
        state = "ALIGNED_BEARISH"
    else:
        state = "INSUFFICIENT_DATA"

    def display(timeframe: str) -> str:
        return (directions[timeframe] or "missing").upper()

    return {
        "symbol": analysis.asset,
        "candidate": candidate,
        "M5": display("5m"), "M15": display("15m"),
        "H1": display("1h"), "H4": display("4h"),
        "D1": display("1d"), "W1": display("1w"),
        "bull_weight": bullish, "bear_weight": bearish,
        "required_alignment": "ALIGNED_OR_H1+M15/M5",
        "actual_alignment": f"{state}_{score}",
    }


def _enum_text(value) -> str:
    raw = getattr(value, "value", value)
    return str(raw or "").casefold()


def _candidate_reason(analysis) -> str:
    reasons = analysis.waiting_conditions or analysis.invalidation_conditions
    return str(reasons[0] if reasons else analysis.summary)


def _candidate_blocker(analysis) -> str:
    reason = _candidate_reason(analysis).casefold()
    validation = analysis.trade_plan_validation
    problems = " ".join(validation.problems).casefold() if validation else ""
    plan_reason = problems or reason
    if any(
        getattr(item, "category", "") == "signal_safety"
        for item in analysis.reasons_against
    ):
        return "SAFETY_GUARD"
    if any(token in reason for token in ("yeterince güncel değil", "cache yaşı", "verisi mevcut değil")):
        return "FRESHNESS_GATE"
    if EXECUTION_DISTANCE_CODE.casefold() in problems:
        return "EXECUTION_DISTANCE"
    if validation is not None and not validation.is_valid:
        if "minimum risk/getiri" in plan_reason:
            return "MIN_RR"
        if "stop" in plan_reason or "geçersizlik seviyesi" in plan_reason:
            return "STOP_VALIDATION"
        if "hedef" in plan_reason or "karşıt bölge" in plan_reason:
            return "TARGET_VALIDATION"
        return "TRADE_PLAN"
    if any(token in reason for token in ("uygulama kalitesi", "spread", "bid/ask", "canlı fiyat", "market closed", "piyasa kapalı")):
        return "EXECUTION_GATE"
    if "yüksek etkili" in reason or "seans" in reason:
        return "SESSION_GATE"
    if "manipülasyon rejiminde" in reason:
        return "MANIPULATION_REGIME"
    if "fiyat hareketi kanıtları" in reason and "çelişiyor" in reason:
        return "PRICE_ACTION_CONTRADICTION"
    if "korelasyon kanıtları" in reason and "çelişiyor" in reason:
        return "CORRELATION_CONTRADICTION"
    if "haber ve makro kanıtlar" in reason and "çelişiyor" in reason:
        return "MACRO_NEWS_CONFLICT"
    if (
        "teyitli kapanış ve yapı doğrulaması" in reason
        or "piyasa rejimi güvenilir biçimde sınıflandırılamadığı" in reason
    ):
        return "REGIME_GATE"
    if any(token in reason for token in ("volatilite", "rollover anomalisi")):
        return "VOLATILITY_GATE"
    if any(token in reason for token in ("fazla uzamış", "fiyat kovalanmamalı")):
        return "CHASE_GATE"
    if any(token in reason for token in ("piyasa yapısı", "price action", "yapı teyidi")) and "yönsel bir avantaj" not in reason:
        return "STRUCTURE_GATE"
    if "yönsel bir avantaj sunmuyor" in reason:
        return "NO_DIRECTION"
    if any(token in reason for token in ("trend uyumu", "teknik göstergeler", "adx", "trend işlemi")):
        return "TREND_ALIGNMENT"
    if "teknik kanıt kalitesi" in reason:
        context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
        return (
            "CONFIRMATION_DATA_UNAVAILABLE"
            if context.get("confirmation_tier") == "CONFIRMATION_DATA_UNAVAILABLE"
            else "CONFIRMATION_MISSING"
        )
    if any(token in reason for token in ("a/a+", "ek teyit")):
        context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
        if context.get("confirmation_tier") == "CONFIRMATION_DATA_UNAVAILABLE":
            return "CONFIRMATION_DATA_UNAVAILABLE"
        if context.get("confirmation_tier") == "INSUFFICIENT_CONFIRMATION":
            return "CONFIRMATION_MISSING"
        return "QUALITY_THRESHOLD"
    if any(token in reason for token in ("işlem planı", "kurulum atr", "referans fiyat")):
        return "TRADE_PLAN"
    return "OTHER"


def _safe_log_value(value: object) -> str:
    return str(value or "").replace("\r", " ").replace("\n", " ").replace("|", "/")[:300]


def _required_ai_block_code(review) -> str | None:
    """Backward-compatible required-AI helper used by existing callers/tests."""
    return _ai_block_code(review, required=True)


def _trade_review_log_reason(review, web_research) -> str:
    if (
        review.verdict == TradeAIVerdict.REJECT and web_research is not None
        and web_research.overall_web_bias == TradeWebBias.CONTRADICTS
    ):
        return "FRESH_WEB_EVIDENCE_CONTRADICTS"
    return review.decision_reason


def _ai_review_wait(analysis, code: str):
    reason = {
        "AI_REJECTED": "AI_REJECTED: OpenAI son kontrolü deterministik işlem adayını reddetti.",
        "AI_NO_OPINION": "AI_NO_OPINION: OpenAI son kontrolü yeterli kanıtla görüş bildiremedi.",
        "AI_REVIEW_UNAVAILABLE": "AI_REVIEW_UNAVAILABLE: Zorunlu OpenAI son kontrolü tamamlanamadı.",
        "WEB_RESEARCH_UNAVAILABLE": "WEB_RESEARCH_UNAVAILABLE: Zorunlu güncel web araştırması tamamlanamadı.",
        "AI_REVIEW_BUDGET_NOT_SELECTED": "AI_REVIEW_BUDGET_NOT_SELECTED: Bu scan için daha güçlü A/A+ adayı seçildi; zorunlu AI kontrolü yapılmadan sinyal gönderilmedi.",
    }[code]
    evidence = AnalysisReason("ai_trade_review", reason, -100, "OpenAITradeReviewer")
    return replace(
        analysis, decision=Decision.WAIT, trade_idea=None,
        summary=f"WAIT: {reason}",
        reasons_against=tuple(analysis.reasons_against) + (evidence,),
        waiting_conditions=tuple(analysis.waiting_conditions) + (reason,),
        wait_severity=WaitSeverity.HARD_BLOCK,
    )


def _safety_watch(analysis, blockers):
    reasons = tuple(str(item) for item in blockers)
    reason = "SETUP_WATCH: " + " ".join(reasons)
    evidence = AnalysisReason("signal_safety", reason, -100, "DeterministicSignalSafety")
    return replace(
        analysis, decision=Decision.WAIT, trade_idea=None,
        summary=f"WAIT: {reason}",
        reasons_against=tuple(analysis.reasons_against) + (evidence,),
        waiting_conditions=tuple(analysis.waiting_conditions) + (reason,),
        wait_severity=WaitSeverity.HARD_BLOCK,
    )


def _attach_confirmed_setup_watches(analysis, watches):
    if not watches:
        return analysis
    context = dict(analysis.review_context)
    context["confirmed_setup_watches"] = tuple(watches)
    return replace(analysis, review_context=context)


def _register_setup_watch(memory, analysis, safety, now: datetime) -> None:
    if os.getenv("SETUP_WATCH_RECHECK_ENABLED", "true").lower() != "true":
        return
    if analysis.setup_quality not in {SetupQuality.A, SetupQuality.A_PLUS}:
        return
    codes = {str(item).split(":", 1)[0] for item in safety.hard_blockers}
    if codes != {"OPPOSING_ZONE_ENTRY"} or analysis.trade_idea is None:
        return
    zone = safety.metrics.get("opposing_zone")
    if not isinstance(zone, dict):
        return
    ttl = max(15, int(os.getenv("SETUP_WATCH_TTL_MINUTES", "90")))
    memory.upsert_setup_watch(
        symbol=analysis.asset, direction=analysis.decision.value,
        setup_quality=analysis.setup_quality.value, confidence=analysis.confidence,
        invalidation=analysis.trade_idea.invalidation, zone=zone, now=now,
        ttl_minutes=ttl,
    )
    LOG.info(
        "SETUP_WATCH_REGISTERED | symbol=%s | direction=%s | quality=%s | "
        "confidence=%s | zone=%s_%s | lower=%s | upper=%s | ttl_minutes=%s",
        analysis.asset, analysis.decision.value, analysis.setup_quality.value,
        analysis.confidence, zone.get("timeframe"), zone.get("kind"),
        zone.get("lower"), zone.get("upper"), ttl,
    )


def _observe_setup_watches(memory, symbol, snapshot, now: datetime):
    if os.getenv("SETUP_WATCH_RECHECK_ENABLED", "true").lower() != "true":
        return ()
    try:
        series = snapshot.get(Timeframe.M5)
        candle = series.latest
        confirmed = memory.observe_setup_watches(
            symbol, candle_at=candle.timestamp, high=candle.high, low=candle.low,
            close=candle.close, now=now,
        )
    except Exception as exc:
        LOG.warning(
            "SETUP_WATCH_RECHECK | symbol=%s | result=UNAVAILABLE | error=%s",
            symbol, type(exc).__name__,
        )
        return ()
    if confirmed:
        LOG.info(
            "SETUP_WATCH_RECHECK | symbol=%s | result=CONFIRMED | count=%s | "
            "directions=%s",
            symbol, len(confirmed),
            ",".join(str(item.get("direction")) for item in confirmed),
        )
    return confirmed



_CHASE_PULLBACK_MARKETS = frozenset({
    "XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS",
    "NAS100", "US30", "SPX500", "GER40", "UK100", "FRA40", "EU50",
    "JPN225", "HK50", "AUS200",
})

def _register_chase_pullback_watch(
    memory, analysis, raw_direction, diagnostic, execution, now: datetime,
) -> bool:
    """Persist only exceptionally strong CHASE setups for a safer pullback.

    This never converts CHASE into a signal.  A later closed M5 candle must retrace
    by the configured ATR distance, after which the ordinary full pipeline runs
    again with fresh trend/structure/RR/AI/live-execution checks.
    """
    if os.getenv("CHASE_PULLBACK_WATCH_ENABLED", "true").lower() != "true":
        return False
    if analysis.asset not in _CHASE_PULLBACK_MARKETS:
        return False
    if raw_direction not in {"BUY", "SELL"}:
        return False
    if diagnostic.get("blocked_at") != "CHASE_GATE":
        return False
    if getattr(execution, "market_open", None) is not True:
        return False
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    if context.get("trend_path") != "STRICT":
        return False
    if context.get("confirmation_tier") != "STRONG_CONFIRMATION":
        return False
    if bool(context.get("price_action_contradiction")):
        return False
    try:
        opposing = int(context.get("trend_opposing_weight", 100))
        max_opposing = int(os.getenv("CHASE_PULLBACK_MAX_OPPOSING_WEIGHT", "5"))
        min_confidence = int(os.getenv("CHASE_PULLBACK_MIN_CONFIDENCE", "68"))
        technical = context.get("technical", {})
        setup_atr = float(technical.get("setup_atr") or technical.get("atr") or 0.0)
        latest = context.get("latest_closed_candles", {}).get("5m", {})
        reference = float(latest.get("close"))
        trigger_atr = float(os.getenv("CHASE_PULLBACK_TRIGGER_ATR", "0.35"))
    except (TypeError, ValueError, AttributeError):
        return False
    if analysis.confidence < max(0, min(100, min_confidence)):
        return False
    if opposing > max(0, max_opposing) or setup_atr <= 0 or reference <= 0:
        return False
    trigger_atr = max(0.20, min(1.25, trigger_atr))
    side = 1.0 if raw_direction == "BUY" else -1.0
    trigger_price = reference - side * setup_atr * trigger_atr
    ttl = max(15, int(os.getenv("CHASE_PULLBACK_WATCH_TTL_MINUTES", "180")))
    memory.upsert_chase_pullback_watch(
        symbol=analysis.asset, direction=raw_direction, confidence=analysis.confidence,
        reference_price=reference, trigger_price=trigger_price, setup_atr=setup_atr,
        now=now, ttl_minutes=ttl,
    )
    LOG.info(
        "CHASE_PULLBACK_WATCH_REGISTERED | symbol=%s | direction=%s | "
        "confidence=%s | reference=%s | trigger=%s | trigger_atr=%.2f | "
        "opposing_weight=%s | ttl_minutes=%s | action=WAIT_FOR_PULLBACK",
        analysis.asset, raw_direction, analysis.confidence, reference, trigger_price,
        trigger_atr, opposing, ttl,
    )
    return True


def _observe_chase_pullback_watches(memory, symbol, snapshot, now: datetime):
    if os.getenv("CHASE_PULLBACK_WATCH_ENABLED", "true").lower() != "true":
        return ()
    try:
        candle = snapshot.get(Timeframe.M5).latest
        ready = memory.observe_chase_pullback_watches(
            symbol, candle_at=candle.timestamp, high=candle.high, low=candle.low,
            close=candle.close, now=now,
        )
    except Exception as exc:
        LOG.warning(
            "CHASE_PULLBACK_WATCH_RECHECK | symbol=%s | result=UNAVAILABLE | error=%s",
            symbol, type(exc).__name__,
        )
        return ()
    if ready:
        LOG.info(
            "CHASE_PULLBACK_WATCH_RECHECK | symbol=%s | result=PULLBACK_REACHED | "
            "count=%s | directions=%s | action=FULL_PIPELINE_RECHECK",
            symbol, len(ready), ",".join(str(item.get("direction")) for item in ready),
        )
    return ready

def _register_rr_retest_watch(
    memory, analysis, raw_direction, diagnostic, execution, now: datetime,
) -> bool:
    """Persist only strong, near-threshold RR plans for a better entry.

    This never promotes the current analysis and never lowers configured RR.
    A future scan still has to pass every normal deterministic and AI gate.
    """
    if os.getenv("RR_RETEST_WATCH_ENABLED", "true").lower() != "true":
        return False
    if raw_direction not in {"BUY", "SELL"}:
        return False
    if diagnostic.get("blocked_at") != "MIN_RR":
        return False
    if getattr(execution, "market_open", None) is not True:
        return False
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    if context.get("trend_path") != "STRICT":
        return False
    allowed_confirmations = {"STRONG_CONFIRMATION"}
    if os.getenv(
        "TARGET_BREAKOUT_WATCH_ALLOW_NORMAL_CONFIRMATION", "true",
    ).lower() == "true":
        allowed_confirmations.add("NORMAL_CONFIRMATION")
    if context.get("confirmation_tier") not in allowed_confirmations:
        return False
    try:
        minimum_confidence = int(os.getenv("RR_RETEST_WATCH_MIN_CONFIDENCE", "64"))
        maximum_opposing = int(os.getenv("RR_RETEST_WATCH_MAX_OPPOSING_WEIGHT", "5"))
        maximum_pullback_atr = float(os.getenv("RR_RETEST_WATCH_MAX_PULLBACK_ATR", "1.25"))
        minimum_risk_atr = float(os.getenv("RR_RETEST_WATCH_MIN_REMAINING_RISK_ATR", "0.35"))
        opposing_weight = int(context.get("trend_opposing_weight", 100))
    except (TypeError, ValueError):
        return False
    if analysis.confidence < max(0, min(100, minimum_confidence)):
        return False
    if opposing_weight > max(0, maximum_opposing):
        return False
    validation = analysis.trade_plan_validation
    if validation is None or not validation.tp_rr_values:
        return False
    try:
        reference = float(validation.reference_price)
        stop_distance = float(validation.stop_distance)
        setup_atr = float(validation.setup_atr)
        actual_rr = float(validation.tp_rr_values[0])
        minimum_rr = float(validation.minimum_rr)
    except (TypeError, ValueError, AttributeError):
        return False
    if stop_distance <= 0 or setup_atr <= 0 or not 0.0 <= actual_rr < minimum_rr:
        return False
    side = 1.0 if raw_direction == "BUY" else -1.0
    stop_price = reference - side * stop_distance
    target_price = reference + side * actual_rr * stop_distance
    desired_entry = (target_price + minimum_rr * stop_price) / (1.0 + minimum_rr)

    # A bad current RR is an entry-timing problem only when a realistic M5 pullback
    # can repair it without placing the new entry almost on top of the stop.  The
    # watch never creates a signal: a later closed M5 candle merely triggers the
    # full deterministic + web + AI pipeline again with fresh market levels.
    pullback_atr = abs(reference - desired_entry) / setup_atr
    remaining_risk_atr = abs(desired_entry - stop_price) / setup_atr
    maximum_pullback_atr = max(0.25, maximum_pullback_atr)
    minimum_risk_atr = max(0.10, minimum_risk_atr)
    if pullback_atr > maximum_pullback_atr or remaining_risk_atr < minimum_risk_atr:
        LOG.info(
            "RR_RETEST_WATCH_SKIPPED | symbol=%s | direction=%s | "
            "current_rr=%.2f | minimum_rr=%.2f | desired_entry=%s | "
            "pullback_atr=%.2f | max_pullback_atr=%.2f | "
            "remaining_risk_atr=%.2f | min_remaining_risk_atr=%.2f | "
            "reason=ENTRY_REPAIR_NOT_DEFENDABLE",
            analysis.asset, raw_direction, actual_rr, minimum_rr, desired_entry,
            pullback_atr, maximum_pullback_atr, remaining_risk_atr, minimum_risk_atr,
        )
        return False
    ttl = max(15, int(os.getenv("RR_RETEST_WATCH_TTL_MINUTES", "180")))
    memory.upsert_rr_retest_watch(
        symbol=analysis.asset, direction=raw_direction,
        confidence=analysis.confidence, current_rr=actual_rr,
        minimum_rr=minimum_rr, reference_price=reference,
        stop_price=stop_price, target_price=target_price,
        desired_entry=desired_entry, now=now, ttl_minutes=ttl,
    )
    LOG.info(
        "RR_RETEST_WATCH_REGISTERED | symbol=%s | direction=%s | "
        "confidence=%s | current_rr=%.2f | minimum_rr=%.2f | "
        "reference_price=%s | desired_entry=%s | pullback_atr=%.2f | "
        "remaining_risk_atr=%.2f | action=WAIT_ENTRY_FULL_PIPELINE_RECHECK | "
        "ttl_minutes=%s",
        analysis.asset, raw_direction, analysis.confidence, actual_rr,
        minimum_rr, reference, desired_entry, pullback_atr, remaining_risk_atr, ttl,
    )
    return True


def _observe_rr_retest_watches(memory, symbol, snapshot, now: datetime):
    if os.getenv("RR_RETEST_WATCH_ENABLED", "true").lower() != "true":
        return ()
    try:
        candle = snapshot.get(Timeframe.M5).latest
        ready = memory.observe_rr_retest_watches(
            symbol, candle_at=candle.timestamp, high=candle.high,
            low=candle.low, close=candle.close, now=now,
        )
    except Exception as exc:
        LOG.warning(
            "RR_RETEST_WATCH_RECHECK | symbol=%s | result=UNAVAILABLE | error=%s",
            symbol, type(exc).__name__,
        )
        return ()
    if ready:
        LOG.info(
            "RR_RETEST_WATCH_RECHECK | symbol=%s | result=ENTRY_REACHED | "
            "count=%s | directions=%s | action=FULL_PIPELINE_RECHECK",
            symbol, len(ready),
            ",".join(str(item.get("direction")) for item in ready),
        )
    return ready


def _register_target_breakout_watch(
    memory, analysis, raw_direction, diagnostic, execution, now: datetime,
) -> bool:
    """Watch a near real target; never make the current setup actionable."""
    if os.getenv("TARGET_BREAKOUT_WATCH_ENABLED", "true").lower() != "true":
        return False
    if raw_direction not in {"BUY", "SELL"}:
        return False
    if diagnostic.get("blocked_at") != "MIN_RR":
        return False
    if getattr(execution, "market_open", None) is not True:
        return False
    validation = analysis.trade_plan_validation
    watch = getattr(validation, "target_breakout_watch", None)
    if validation is None or watch is None or not validation.tp_rr_values:
        return False
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    audit = context.get("decision_gate_audit", {})
    if not isinstance(audit, dict):
        return False
    if any(audit.get(gate) != "PASS" for gate in (
        "volatility", "execution", "trend", "structure",
        "price_action", "correlation", "stop", "targets",
    )):
        return False
    if context.get("trend_path") != "STRICT":
        return False
    allowed_confirmations = {"STRONG_CONFIRMATION"}
    if os.getenv(
        "TARGET_BREAKOUT_WATCH_ALLOW_NORMAL_CONFIRMATION", "true",
    ).lower() == "true":
        allowed_confirmations.add("NORMAL_CONFIRMATION")
    if context.get("confirmation_tier") not in allowed_confirmations:
        return False
    if context.get("price_action_contradiction") is True:
        return False
    if context.get("regime_gate_actual") not in {
        "strong_trend", "breakout", "expansion",
    }:
        return False
    try:
        minimum_confidence = int(os.getenv(
            "TARGET_BREAKOUT_WATCH_MIN_CONFIDENCE", "65",
        ))
        maximum_opposing = int(os.getenv(
            "TARGET_BREAKOUT_WATCH_MAX_OPPOSING_WEIGHT", "25",
        ))
        opposing_weight = int(context.get("trend_opposing_weight", 100))
        reference = float(validation.reference_price)
        stop_distance = float(validation.stop_distance)
        current_rr = float(validation.tp_rr_values[0])
        minimum_rr = float(validation.minimum_rr)
    except (TypeError, ValueError):
        return False
    if analysis.confidence < max(0, min(100, minimum_confidence)):
        return False
    if opposing_weight > max(0, maximum_opposing) or stop_distance <= 0:
        return False
    side = 1.0 if raw_direction == "BUY" else -1.0
    stop_price = reference - side * stop_distance
    ttl = max(15, int(os.getenv(
        "TARGET_BREAKOUT_WATCH_TTL_MINUTES", "180",
    )))
    memory.upsert_target_breakout_watch(
        symbol=analysis.asset, direction=raw_direction,
        confidence=analysis.confidence, current_rr=current_rr,
        minimum_rr=minimum_rr, reference_price=reference,
        stop_price=stop_price,
        farther_target_price=watch.farther_target_price,
        zone_lower=watch.zone_lower, zone_upper=watch.zone_upper,
        zone_timeframe=watch.zone_timeframe.value,
        zone_label=watch.zone_label, zone_kind=watch.zone_kind,
        breakout_buffer=watch.breakout_buffer,
        now=now, ttl_minutes=ttl,
    )
    LOG.info(
        "TARGET_BREAKOUT_WATCH_REGISTERED | symbol=%s | direction=%s | "
        "confidence=%s | current_rr=%.2f | minimum_rr=%.2f | "
        "zone_timeframe=%s | zone_label=%s | zone_lower=%s | zone_upper=%s | "
        "farther_target=%s | farther_target_rr=%.2f | ttl_minutes=%s",
        analysis.asset, raw_direction, analysis.confidence, current_rr,
        minimum_rr, watch.zone_timeframe.value, watch.zone_label,
        watch.zone_lower, watch.zone_upper, watch.farther_target_price,
        watch.farther_target_rr, ttl,
    )
    return True


def _observe_target_breakout_watches(memory, symbol, snapshot, now: datetime):
    if os.getenv("TARGET_BREAKOUT_WATCH_ENABLED", "true").lower() != "true":
        return ()
    try:
        candle = snapshot.get(Timeframe.M5).latest
        ready = memory.observe_target_breakout_watches(
            symbol, candle_at=candle.timestamp, high=candle.high,
            low=candle.low, close=candle.close, now=now,
        )
    except Exception as exc:
        LOG.warning(
            "TARGET_BREAKOUT_WATCH_RECHECK | symbol=%s | "
            "result=UNAVAILABLE | error=%s",
            symbol, type(exc).__name__,
        )
        return ()
    if ready:
        LOG.info(
            "TARGET_BREAKOUT_WATCH_RECHECK | symbol=%s | result=RETEST_CONFIRMED | "
            "count=%s | directions=%s | action=FULL_PIPELINE_RECHECK",
            symbol, len(ready),
            ",".join(str(item.get("direction")) for item in ready),
        )
    return ready


def _live_execution_watch(analysis, blockers):
    reasons = tuple(str(item) for item in blockers)
    reason = "SETUP_WATCH: IG son fiyat yürütme kontrolü geçilmedi. " + " ".join(reasons)
    evidence = AnalysisReason("live_execution", reason, -100, "IGFinalExecutionGate")
    return replace(
        analysis, decision=Decision.WAIT, trade_idea=None,
        summary=f"WAIT: {reason}",
        reasons_against=tuple(analysis.reasons_against) + (evidence,),
        waiting_conditions=tuple(analysis.waiting_conditions) + (reason,),
        wait_severity=WaitSeverity.HARD_BLOCK,
    )


def _loss_streak_watch(analysis, streak: int, limit: int):
    reason = (
        f"SETUP_WATCH: Sonuç takibinde art arda {streak} kayıp görüldü; "
        f"{limit} kayıp güvenlik sınırı nedeniyle yeni sinyal gönderimi durduruldu."
    )
    evidence = AnalysisReason("loss_streak", reason, -100, "AnalysisMemory")
    return replace(
        analysis, decision=Decision.WAIT, trade_idea=None,
        summary=f"WAIT: {reason}",
        reasons_against=tuple(analysis.reasons_against) + (evidence,),
        waiting_conditions=tuple(analysis.waiting_conditions) + (reason,),
        wait_severity=WaitSeverity.HARD_BLOCK,
    )


def _capital_protection_watch(analysis, detail: str):
    reason = f"SERMAYE_KORUMA: {detail}"
    evidence = AnalysisReason("capital_protection", reason, -100, "CapitalProtectionPolicy")
    return replace(
        analysis, decision=Decision.WAIT, trade_idea=None,
        summary=f"WAIT: {reason}",
        reasons_against=tuple(analysis.reasons_against) + (evidence,),
        waiting_conditions=tuple(analysis.waiting_conditions) + (reason,),
        wait_severity=WaitSeverity.HARD_BLOCK,
    )


def _safe_daily_signal_count(memory, now: datetime) -> int:
    getter = getattr(memory, "daily_signal_count", None)
    if not callable(getter):
        return 0
    try:
        return max(0, int(getter(
            now,
            timezone_offset_hours=int(os.getenv(
                "SIGNAL_DAY_TIMEZONE_OFFSET_HOURS", "3",
            )),
        )))
    except (TypeError, ValueError):
        LOG.warning("CAPITAL_PROTECTION_DAILY_COUNT | result=UNAVAILABLE")
        return 0


def _safe_strategy_performance(memory, strategy_version: str, window: int) -> dict[str, float | int]:
    getter = getattr(memory, "strategy_performance", None)
    if not callable(getter):
        return {"sample_size": 0, "wins": 0, "losses": 0, "win_rate": 0.0}
    try:
        result = getter(strategy_version, limit=window)
        return {
            "sample_size": max(0, int(result.get("sample_size", 0))),
            "wins": max(0, int(result.get("wins", 0))),
            "losses": max(0, int(result.get("losses", 0))),
            "win_rate": max(0.0, min(100.0, float(result.get("win_rate", 0.0)))),
        }
    except (AttributeError, TypeError, ValueError):
        LOG.warning("CAPITAL_PROTECTION_PERFORMANCE | result=UNAVAILABLE")
        return {"sample_size": 0, "wins": 0, "losses": 0, "win_rate": 0.0}


def _safe_consecutive_realized_losses(memory) -> int:
    getter = getattr(memory, "consecutive_realized_losses", None)
    if not callable(getter):
        return 0
    try:
        return max(0, int(getter()))
    except (TypeError, ValueError):
        LOG.warning(
            "LOSS_STREAK_GUARD | result=IGNORED | "
            "reason=INVALID_CONSECUTIVE_LOSS_VALUE"
        )
        return 0


def _cooldown_wait(analysis):
    """Convert a pre-AI cooldown skip to WAIT without blaming OpenAI."""
    reason = (
        "COOLDOWN: Bu sembol için önceki sinyalin kalıcı bekleme süresi "
        "henüz tamamlanmadı; OpenAI ve Telegram aşamaları çalıştırılmadı."
    )
    evidence = AnalysisReason("cooldown", reason, -100, "PersistentCooldown")
    return replace(
        analysis, decision=Decision.WAIT, trade_idea=None,
        summary=f"WAIT: {reason}",
        reasons_against=tuple(analysis.reasons_against) + (evidence,),
        waiting_conditions=tuple(analysis.waiting_conditions) + (reason,),
        wait_severity=WaitSeverity.HARD_BLOCK,
    )


def _log_realized_winrates(memory: AnalysisMemory) -> None:
    for report in memory.realized_winrate_report():
        overall = report["overall"]
        a_plus = report["A+"]
        a_quality = report["A"]
        LOG.info(
            "REALIZED_WINRATE | window=%s | sample=%s | complete=%s | overall=%s%% (%s/%s) | A_plus=%s%% (%s/%s) | A=%s%% (%s/%s)",
            report["window"], report["sample_size"], report["complete"],
            _rate_for_log(overall["win_rate"]), overall["wins"], overall["sample_size"],
            _rate_for_log(a_plus["win_rate"]), a_plus["wins"], a_plus["sample_size"],
            _rate_for_log(a_quality["win_rate"]), a_quality["wins"], a_quality["sample_size"],
        )
        for segment in report["warnings"]:
            metrics = report[segment]
            LOG.warning(
                "REALIZED_WINRATE_WARNING | window=%s | segment=%s | winrate=%s%% | threshold=%s%% | sample=%s",
                report["window"], segment, _rate_for_log(metrics["win_rate"]),
                _rate_for_log(report["warning_threshold"]), metrics["sample_size"],
            )


def _rate_for_log(value) -> str:
    return "N/A" if value is None else f"{float(value):.2f}"


def _refresh_policy(profile, provider, now: datetime):
    """Asset/session-aware refresh cadence, independent of five-minute analysis frequency."""
    policy = dict(DEEP_REFRESH_SECONDS["WARM"])
    if not hasattr(provider, "provider_name") or not hasattr(profile, "asset_class") or not hasattr(profile, "active_sessions"):
        return policy
    session = assess_session(profile, now)
    if provider.provider_name(profile.symbol) != "twelvedata":
        if session.relevant:
            policy.update({
                Timeframe.H1: _seconds("YFINANCE_ACTIVE_H1_REFRESH_SEC", 7200),
                Timeframe.M15: _seconds("YFINANCE_ACTIVE_15M_REFRESH_SEC", 1800),
                Timeframe.M5: _seconds("YFINANCE_ACTIVE_5M_REFRESH_SEC", 900),
            })
        else:
            policy.update({
                Timeframe.H1: _seconds("YFINANCE_OFFSESSION_H1_REFRESH_SEC", 21600),
                Timeframe.M15: _seconds("YFINANCE_OFFSESSION_15M_REFRESH_SEC", 7200),
                Timeframe.M5: _seconds("YFINANCE_OFFSESSION_5M_REFRESH_SEC", 3600),
            })
        return policy
    policy.update({
        Timeframe.WEEKLY: 604800, Timeframe.DAILY: 86400,
        Timeframe.H4: 43200,
    })
    core_fast = profile.symbol in {"XAU/USD", "XAG/USD", "WTI", "BRENT"}
    if session.relevant:
        policy[Timeframe.H1] = _seconds("TWELVEDATA_CORE_H1_REFRESH_SEC", 14400) if core_fast else _seconds("TWELVEDATA_SECONDARY_H1_REFRESH_SEC", 21600)
        policy[Timeframe.M15] = _seconds("TWELVEDATA_CORE_15M_REFRESH_SEC", 7200) if core_fast else _seconds("TWELVEDATA_SECONDARY_15M_REFRESH_SEC", 14400)
        policy[Timeframe.M5] = {
            "XAU/USD": _seconds("TWELVEDATA_XAU_XAG_5M_REFRESH_SEC", 900),
            "XAG/USD": _seconds("TWELVEDATA_XAU_XAG_5M_REFRESH_SEC", 900),
            "WTI": _seconds("TWELVEDATA_WTI_BRENT_5M_REFRESH_SEC", 1800),
            "BRENT": _seconds("TWELVEDATA_WTI_BRENT_5M_REFRESH_SEC", 1800),
        }.get(profile.symbol, _seconds("TWELVEDATA_SECONDARY_5M_REFRESH_SEC", 14400))
    else:
        policy[Timeframe.H1] = _seconds("TWELVEDATA_OFFSESSION_H1_REFRESH_SEC", 28800)
        policy[Timeframe.M15] = _seconds("TWELVEDATA_OFFSESSION_CORE_15M_REFRESH_SEC", 14400) if core_fast else _seconds("TWELVEDATA_OFFSESSION_SECONDARY_15M_REFRESH_SEC", 28800)
        policy[Timeframe.M5] = _seconds("TWELVEDATA_OFFSESSION_XAU_XAG_5M_REFRESH_SEC", 3600) if profile.symbol in {"XAU/USD", "XAG/USD"} else _seconds("TWELVEDATA_OFFSESSION_WTI_BRENT_5M_REFRESH_SEC", 7200) if core_fast else _seconds("TWELVEDATA_OFFSESSION_SECONDARY_5M_REFRESH_SEC", 28800)
    return policy


def _seconds(name: str, default: int) -> int:
    return max(1, int(os.getenv(name, str(default))))


def _apply_data_freshness_gate(
    analysis, profile, provider, snapshot, now: datetime,
    freshness: dict[str, object] | None = None,
):
    """Apply the same closed-candle truth used by execution and telemetry."""
    if analysis.decision not in {Decision.BUY, Decision.SELL}:
        return analysis
    policy = _refresh_policy(profile, provider, now)
    freshness = freshness or _evaluate_snapshot_freshness(
        provider, profile.symbol, snapshot, policy, now,
    )
    if freshness["data_fresh"]:
        return analysis
    stale = []
    evaluations = freshness["evaluations"]
    for timeframe in (Timeframe.M5, Timeframe.M15, Timeframe.H1):
        evaluation = evaluations[timeframe]
        if evaluation.data_fresh:
            continue
        if evaluation.latest_completed_candle is None:
            stale.append(f"{timeframe.value} verisi mevcut değil")
        else:
            stale.append(
                f"{timeframe.value} kapanmış mum yaşı/expected candle kontrolü "
                f"{policy[timeframe] // 60} dakikalık limiti karşılamıyor"
            )
    reason = "Yeni bir işlem girişi için kısa vadeli piyasa verisi yeterince güncel değil. " + "; ".join(stale) + "."
    evidence = AnalysisReason("data_freshness", reason, -100, "provider closed-candle freshness")
    return replace(
        analysis, decision=Decision.WAIT, trade_idea=None,
        summary=f"WAIT: {reason}", reasons_against=tuple(analysis.reasons_against) + (evidence,),
        waiting_conditions=tuple(analysis.waiting_conditions) + (reason,),
        setup_quality=SetupQuality.B, wait_severity=WaitSeverity.HARD_BLOCK,
    )


def _log_market_data_summary(
    provider, *, instance_id: str | None = None, scan_id: int | None = None,
) -> None:
    if hasattr(provider, "stream_statuses"):
        for status in provider.stream_statuses():
            LOG.info(
                "IG_STREAM_STATUS | symbol=%s | price_connected=%s | chart_connected=%s | "
                "last_price_age_seconds=%s | last_completed_m5_age_seconds=%s | "
                "dealing_flag=%s | delayed_price=%s",
                status["symbol"], str(bool(status["price_connected"])).lower(),
                str(bool(status["chart_connected"])).lower(),
                status["last_price_age_seconds"] if status["last_price_age_seconds"] is not None else "unknown",
                status["last_completed_m5_age_seconds"] if status["last_completed_m5_age_seconds"] is not None else "unknown",
                status["dealing_flag"], str(bool(status["delayed_price"])).lower(),
            )
    if hasattr(provider, "canonical_warmup_status"):
        for status in provider.canonical_warmup_status():
            coverage = status["coverage"]
            target = status["target"]
            LOG.info(
                "IG_CANONICAL_WARMUP | symbol=%s | M5=%s/%s | M15=%s/%s | H1=%s/%s | "
                "H4=%s/%s | D1=%s/%s | W1=%s/%s | ready=%s",
                status["symbol"], coverage[Timeframe.M5], target,
                coverage[Timeframe.M15], target, coverage[Timeframe.H1], target,
                coverage[Timeframe.H4], target, coverage[Timeframe.DAILY], target,
                coverage[Timeframe.WEEKLY], target, str(bool(status["ready"])).lower(),
            )
    if hasattr(provider, "commodity_data_status"):
        for status in provider.commodity_data_status():
            tf = status["timeframes"]
            values = {}
            for timeframe in (
                Timeframe.WEEKLY, Timeframe.DAILY, Timeframe.H4,
                Timeframe.H1, Timeframe.M15, Timeframe.M5,
            ):
                item = tf[timeframe]
                label = "UNAVAILABLE" if not item.get("provider") else (
                    "FRESH" if item.get("fresh") else "STALE"
                )
                values[timeframe] = (
                    label if label == "UNAVAILABLE"
                    else f"{item['display_provider']}/{label}"
                )
                LOG.debug(
                    "COMMODITY_TF_STATUS | symbol=%s | timeframe=%s | provider=%s | "
                    "source_timeframe=%s | rows=%s | latest_completed=%s | "
                    "expected_completed=%s | fresh=%s | resampled=%s | usable=%s | reason=%s",
                    status["symbol"], timeframe.value, item.get("provider") or "unavailable",
                    getattr(item.get("source_timeframe"), "value", item.get("source_timeframe") or timeframe.value),
                    item.get("rows", 0), item.get("latest_completed") or "unknown",
                    item.get("expected_completed") or "unknown",
                    str(bool(item.get("fresh"))).lower(),
                    str(bool(item.get("resampled"))).lower(),
                    str(bool(item.get("usable"))).lower(), item.get("reason", "UNAVAILABLE"),
                )
            reference = status.get("reference") or {}
            LOG.info(
                "COMMODITY_DATA_STATUS | symbol=%s | W1=%s | D1=%s | H4=%s | H1=%s | "
                "M15=%s | M5=%s | reference_provider=%s | reference_source=%s | "
                "reference_price_available=%s | usable_for_analysis=%s",
                status["symbol"], values[Timeframe.WEEKLY], values[Timeframe.DAILY],
                values[Timeframe.H4], values[Timeframe.H1], values[Timeframe.M15],
                values[Timeframe.M5], reference.get("provider", "unavailable"),
                reference.get("source", "unavailable"),
                str(reference.get("price") is not None).lower(),
                str(bool(status["usable_for_analysis"])).lower(),
            )
    if not hasattr(provider, "scan_metrics") or not hasattr(provider, "budget_snapshot"):
        return
    metrics = provider.scan_metrics()
    budget = provider.budget_snapshot()
    LOG.info(
        "MARKET_DATA | requests=%s | cache_hits=%s | cache_misses=%s | 429_count=%s | budget=%s/%s | remaining=%s",
        metrics["http_requests"], metrics["cache_hits"], metrics["cache_misses"], metrics["429_count"],
        budget.used_operational, budget.operational_budget, budget.operational_remaining,
    )
    if "yfinance_downloads" in metrics:
        LOG.info(
            "YF_BATCH | downloads=%s | batches=%s | batch_size=%s | workers=%s | raw_rows=%s | market_missing_removed=%s | repaired=%s | invalid_dropped=%s | max_rows_cached=%s | max_rows_to_analyzer=%s | seconds=%s",
            metrics["yfinance_downloads"], metrics.get("yfinance_batches", 0), metrics.get("yfinance_batch_size", 0),
            metrics.get("yfinance_max_workers", 0), metrics.get("yfinance_raw_rows", 0), metrics.get("yfinance_market_missing_removed", 0),
            metrics.get("yfinance_repaired", 0), metrics.get("yfinance_invalid_dropped", 0),
            metrics.get("yfinance_max_rows_cached", 0), metrics.get("yfinance_max_rows_per_analyzer_series", 0),
            metrics.get("yfinance_cold_start_seconds", 0),
        )
    if "ig_historical_requests" in metrics:
        affected = metrics.get("ig_historical_symbols_affected", ())
        LOG.info(
            "IG_HISTORICAL_STATUS | circuit_open=%s | reason=%s | seconds_remaining=%s | ig_historical_requests=%s | "
            "ig_historical_skips=%s | ig_historical_403=%s | fallback_twelvedata=%s | "
            "fallback_yfinance=%s | symbols_affected=%s | instance_id=%s | scan_id=%s",
            str(bool(metrics.get("ig_historical_circuit_open", False))).lower(),
            metrics.get("ig_historical_circuit_reason", "NONE"),
            metrics.get("ig_historical_circuit_seconds_remaining", 0),
            metrics.get("ig_historical_requests", 0),
            metrics.get("ig_historical_skips", 0),
            metrics.get("ig_historical_403", 0),
            metrics.get("ig_fallback_twelvedata", 0),
            metrics.get("ig_fallback_yfinance", 0),
            ",".join(affected) if affected else "none",
            instance_id or _RUNTIME_INSTANCE_ID,
            scan_id if scan_id is not None else "unavailable",
        )
        LOG.info(
            "IG_STREAM_SUMMARY | subscriptions=%s | connected=%s | ticks_received=%s | "
            "reconnects=%s | stale_symbols=%s",
            metrics.get("ig_stream_subscriptions", 0), metrics.get("ig_stream_connected", 0),
            metrics.get("ig_stream_ticks", 0), metrics.get("ig_stream_reconnects", 0),
            metrics.get("ig_stream_stale_symbols", 0),
        )
        LOG.info(
            "COMMODITY_PROVIDER_PERF | ig_stream_ticks=%s | canonical_db_hits=%s | "
            "ig_historical_requests=%s | ig_historical_points_requested=%s | "
            "ig_gap_repairs=%s | td_requests=%s | yf_requests=%s | legacy_fallbacks=%s",
            metrics.get("ig_stream_ticks", 0), metrics.get("ig_canonical_db_hits", 0),
            metrics.get("ig_historical_requests", 0),
            metrics.get("ig_historical_points_requested", 0), metrics.get("ig_gap_repairs", 0),
            metrics.get("http_requests", 0), metrics.get("yfinance_downloads", 0),
            metrics.get("ig_fallback_twelvedata", 0) + metrics.get("ig_fallback_yfinance", 0),
        )
    LOG.info(
        "TD_BUDGET | used=%s | remaining=%s | operational_remaining=%s",
        budget.used_today, budget.remaining_today, budget.operational_remaining,
    )


def _data_unavailable_cause(exc: Exception) -> str:
    message = str(exc).lower()
    if "commodity_twelvedata_disabled" in message:
        if "insufficient_completed_candles" in message:
            return "INSUFFICIENT_VALID_HISTORY"
        if "candle_age_limit_exceeded" in message or "expected_completed_candle_missing" in message:
            return "FRESHNESS_ISSUE"
        return "IG_YFINANCE_UNAVAILABLE"
    # In a multi-provider failure the terminal Yahoo fallback is more useful
    # than the earlier IG circuit reason. Preserve its precise failure class.
    if "yfinance=" in message or "yf_data_unavailable" in message:
        if "h4_resample_insufficient_valid_candles" in message:
            return "YFINANCE_H4_RESAMPLE_INSUFFICIENT"
        if "insufficient_completed_h1_rows_for_h4" in message:
            return "YFINANCE_H1_DEPTH_INSUFFICIENT"
        if "cache_depth_insufficient" in message:
            return "YFINANCE_CACHE_DEPTH_INSUFFICIENT"
        if "rate_limited" in message or "skipped_circuit" in message:
            return "YFINANCE_RATE_LIMITED"
        if "reason=unavailable" in message:
            return "YFINANCE_NETWORK_UNAVAILABLE"
        if "reason=success" in message:
            return "YFINANCE_INVALID_SUCCESS_STATE"
    for category in (
        "IG_MARKET_CLOSED", "IG_HISTORICAL_UNAVAILABLE", "IG_QUOTE_UNAVAILABLE",
        "IG_AUTH_UNAVAILABLE", "IG_RATE_LIMITED", "IG_UNSUPPORTED_RESOLUTION",
        "IG_UNSUPPORTED_EPIC", "IG_UNKNOWN_ERROR",
    ):
        if category.casefold() in message:
            return category
    if "symbol_not_found" in message:
        return "TWELVEDATA_SYMBOL_NOT_FOUND"
    if "interval_unsupported" in message:
        return "TWELVEDATA_INTERVAL_UNSUPPORTED"
    if "insufficient_daily_for_weekly_resample" in message:
        return "INSUFFICIENT_DAILY_FOR_WEEKLY_RESAMPLE"
    if "rate limit" in message or "rate_limited" in message or "cooldown" in message:
        return "RATE_LIMITED"
    if "cache" in message and "miss" in message:
        return "CACHE_MISS"
    if "twelvedata" in message or "twelve data" in message or "rate limit" in message or "budget" in message:
        return "TWELVEDATA_UNAVAILABLE"
    if "incomplete snapshot" in message or "missing" in message and "timeframe" in message:
        return "TIMEFRAME_MISSING"
    if "insufficient" in message or "no completed" in message or "only live/incomplete" in message:
        return "INSUFFICIENT_VALID_HISTORY"
    if "stale" in message or "fresh" in message:
        return "FRESHNESS_ISSUE"
    if "yahoo" in message or "catalogue mapping" in message:
        return "YAHOO_MAPPING_OR_DATA"
    return "PROVIDER_DATA_UNAVAILABLE"


def _calendar_events():
    now = datetime.now(UTC)
    from .calendar_sources import fetch_calendar_batch
    return fetch_calendar_batch(now-timedelta(hours=1), now+timedelta(days=1), now=now)


def _source_articles() -> tuple[SourceArticle, ...]:
    return tuple(_source_articles_with_health().articles)


def _source_articles_with_health(now: datetime | None = None) -> NewsSourceBatch:
    now = now or datetime.now(UTC)
    feeds = configured_news_feeds()
    maximum_age = timedelta(hours=max(1, int(os.getenv("NEWS_MAX_AGE_HOURS", "24"))))
    fresh: list[SourceArticle] = []
    fetched = expired = parse_failed = succeeded = failed = 0
    for name, url in feeds:
        try:
            articles, source_parse_failed = RssNewsSource(name, url).fetch_with_metrics()
            succeeded += 1
            parse_failed += source_parse_failed
            fetched += len(articles)
            for article in articles:
                if now - article.published_at <= maximum_age:
                    fresh.append(article)
                else:
                    expired += 1
        except Exception as exc:
            failed += 1
            LOG.warning("news_source_unavailable source=%s error=%s", url, exc)
    health = (
        NewsHealthState.SOURCES_UNAVAILABLE if feeds and failed == len(feeds) else
        NewsHealthState.CURRENT_NEWS_FOUND if fresh else
        NewsHealthState.NO_RELEVANT_NEWS
    )
    metrics = NewsFetchMetrics(
        fetched, len(fresh), expired, parse_failed, len(feeds), succeeded, failed,
    )
    LOG.info(
        "NEWS_SOURCES | status=%s | articles_fetched=%s | articles_fresh=%s | "
        "articles_expired=%s | articles_parse_failed=%s | sources_failed=%s/%s",
        health.value, fetched, len(fresh), expired, parse_failed, failed, len(feeds),
    )
    return NewsSourceBatch(tuple(fresh), health, metrics)


def _macro_observations(provider) -> tuple[MacroObservation, ...]:
    observations = []
    for symbol in ("DXY", "US10Y", "VIX"):
        try:
            observations.append(provider.macro_observation(symbol))
        except Exception as exc:
            LOG.warning("macro_source_unavailable symbol=%s error=%s", symbol, exc)
    return tuple(observations)


def _market_state(snapshot) -> IntradayMarketState:
    timeframe = Timeframe.H1 if Timeframe.H1 in snapshot.series else min(snapshot.series, key=lambda item: len(snapshot.get(item).candles))
    candles = snapshot.get(timeframe).candles
    latest = candles[-1]
    baseline = candles[-min(24, len(candles))].close
    change = ((latest.close - baseline) / baseline * 100) if baseline else 0.0
    recent = candles[-min(30, len(candles)):]
    high, low = max(item.high for item in recent), min(item.low for item in recent)
    tolerance = max((high - low) * .1, latest.close * .001)
    direction = Direction.BULLISH if change > .05 else Direction.BEARISH if change < -.05 else Direction.NEUTRAL
    return IntradayMarketState(snapshot.symbol, change, direction, high - latest.close <= tolerance, latest.close - low <= tolerance, snapshot.fetched_at, "V2 closed candles")


def _update_pending_signals(memory: AnalysisMemory, symbol: str, snapshot, now: datetime) -> None:
    timeframe = next((item for item in (Timeframe.M5, Timeframe.M15, Timeframe.H1) if item in snapshot.series), None)
    if timeframe is None:
        return
    duration = {
        Timeframe.M5: timedelta(minutes=5), Timeframe.M15: timedelta(minutes=15),
        Timeframe.H1: timedelta(hours=1),
    }[timeframe]
    candles = snapshot.get(timeframe).candles
    journal_changed = False
    for pending in memory.due_signal_horizons(symbol, now):
        created_at = pending["created_at"]
        due_at = pending["due_at"]
        eligible = tuple(
            candle for candle in candles
            if candle.timestamp >= created_at and candle.timestamp + duration <= due_at
        )
        if not eligible:
            continue
        entry = float(pending["entry"])
        entry_low = float(pending.get("entry_low", entry))
        entry_high = float(pending.get("entry_high", entry))
        stop = float(pending["invalidation"])
        tp1 = float(pending["tp1"])
        tp2 = float(pending["tp2"]) if pending["tp2"] is not None else None
        is_buy = pending["decision"] == "BUY"
        activated = pending.get("activated_at") is not None
        active_candles = []
        activation_time = pending.get("activated_at")
        for candle in eligible:
            # A later horizon re-reads candles from the signal creation time.
            # Do not let price action that occurred before the real entry
            # activation contaminate MFE/MAE or create a false TP/SL hit.
            if activated and activation_time is not None and candle.timestamp < activation_time:
                continue
            if not activated and candle.high >= entry_low and candle.low <= entry_high:
                activated = True
                activation_time = candle.timestamp
                if hasattr(memory, "mark_pending_activated"):
                    memory.mark_pending_activated(
                        str(pending["analysis_id"]), candle.timestamp, entry=entry,
                    )
            if activated:
                active_candles.append(candle)

        highest = max((candle.high for candle in active_candles), default=entry)
        lowest = min((candle.low for candle in active_candles), default=entry)
        favorable = max(0.0, highest - entry) if is_buy else max(0.0, entry - lowest)
        adverse = max(0.0, entry - lowest) if is_buy else max(0.0, highest - entry)
        tp1_hit = False
        tp2_hit = False
        sl_hit = False
        outcome = "NOT_TRIGGERED" if not activated else "UNRESOLVED"
        for candle in active_candles:
            candle_tp1 = candle.high >= tp1 if is_buy else candle.low <= tp1
            candle_tp2 = bool(tp2 is not None and (candle.high >= tp2 if is_buy else candle.low <= tp2))
            candle_sl = candle.low <= stop if is_buy else candle.high >= stop
            tp1_hit = tp1_hit or candle_tp1
            tp2_hit = tp2_hit or candle_tp2
            sl_hit = sl_hit or candle_sl
            if candle_tp1 and candle_sl:
                outcome = "AMBIGUOUS"
                break
            if candle_sl:
                outcome = "LOSS"
                break
            if candle_tp1:
                outcome = "WIN"
                break
        memory.record_signal_snapshot(
            str(pending["analysis_id"]), str(pending["horizon"]), price=eligible[-1].close,
            max_favorable_excursion=favorable, max_adverse_excursion=adverse,
            tp1_hit=tp1_hit, tp2_hit=tp2_hit, sl_hit=sl_hit, outcome=outcome,
        )
        journal_changed = True
        LOG.info(
            "SIGNAL_SNAPSHOT | symbol=%s | horizon=%s | triggered=%s | "
            "activation_time=%s | outcome=%s",
            symbol, pending["horizon"], str(activated).lower(),
            activation_time.isoformat() if activation_time is not None else "none",
            outcome,
        )
        if pending["horizon"] == "4h" and outcome in {"WIN", "LOSS"}:
            risk = abs(entry - stop)
            reward = abs(tp1 - entry)
            r_multiple = reward / risk if outcome == "WIN" and risk > 0 else -1.0
            memory.record_outcome(str(pending["analysis_id"]), outcome, r_multiple)
    if journal_changed:
        _refresh_sent_trade_journal(memory)


def _refresh_sent_trade_journal(memory: AnalysisMemory) -> None:
    """Keep the readable journal current without breaking market scans on I/O."""
    if not hasattr(memory, "export_sent_trade_journal"):
        return
    try:
        path = memory.export_sent_trade_journal()
        LOG.info("SENT_TRADE_JOURNAL_UPDATED | path=%s", path)
    except Exception:
        LOG.exception("SENT_TRADE_JOURNAL_UPDATE_FAILED")


def _decision_context(context: NewsMacroContext):
    events = tuple(CalendarEvent(item.title, item.scheduled_at, item.impact, item.affected_assets, item.title) for item in context.related_calendar_events)
    sentiment = {Direction.BULLISH: Sentiment.BULLISH, Direction.BEARISH: Sentiment.BEARISH, Direction.NEUTRAL: Sentiment.NEUTRAL, Direction.UNKNOWN: Sentiment.NEUTRAL}
    news = tuple(
        NewsItem(event.summary, event.latest_at, sentiment[impact.direction], impact.strength, (context.symbol,), "NewsMacroIntelligence")
        for event in context.events for impact in event.impacts if impact.asset == context.symbol
    )
    macro = tuple(MacroFactor(item.factor, sentiment[item.direction], item.strength, item.rationale) for item in context.macro_evidence)
    return events, news, macro


def _notify(
    text: str, *, symbol: str = "UNKNOWN", decision: str = "UNKNOWN", confidence: int = 0,
) -> bool:
    if os.getenv("V2_TELEGRAM_ENABLED", "false").lower() != "true":
        _TELEGRAM_DELIVERY_META.update(
            http_status=None, error_type="DISABLED",
            chunks_total=0, chunks_sent=0, partial_delivery=False,
        )
        LOG.info("TELEGRAM_SKIPPED | symbol=%s | reason=DISABLED", symbol)
        return False
    if quiet_seconds(datetime.now(UTC)):
        _TELEGRAM_DELIVERY_META.update(http_status=None, error_type="QUIET_HOURS", chunks_total=0, chunks_sent=0, partial_delivery=False)
        return False
    from telegram_engine import send_telegram_result
    result = send_telegram_result(text, symbol=symbol)
    delivered = result.success
    _TELEGRAM_DELIVERY_META.update(
        http_status=result.http_status, error_type=result.error_type,
        chunks_total=result.chunks_total, chunks_sent=result.chunks_sent,
        partial_delivery=result.partial_delivery,
    )
    if delivered:
        LOG.info(
            "TELEGRAM_SENT | symbol=%s | decision=%s | confidence=%s",
            symbol, decision, confidence,
        )
        return True
    LOG.warning(
        "TELEGRAM_FAILED | symbol=%s | decision=%s | reason=DELIVERY_NOT_CONFIRMED",
        symbol, decision,
    )
    return False


def _log_telegram_status() -> None:
    enabled = os.getenv("V2_TELEGRAM_ENABLED", "false").lower() == "true"
    token_present = bool(os.getenv("TG_BOT_TOKEN", "").strip())
    chat_id_present = bool(os.getenv("TG_CHAT_ID", "").strip())
    LOG.info(
        "TELEGRAM_STATUS | enabled=%s | token_present=%s | chat_id_present=%s",
        str(enabled).lower(), str(token_present).lower(), str(chat_id_present).lower(),
    )


def _log_ai_status() -> None:
    LOG.info("FINAL_AI_APPROVAL_STATUS | enabled=%s | disabled_mode=V3_PAPER_ONLY",
             os.getenv("FINAL_AI_APPROVAL_ENABLED", "true").strip().lower())
    LOG.info("NEWS_INTERPRETATION_MODE | semantic_ai=%s | source_news_and_calendar=enabled",
             os.getenv("NEWS_AI_ENABLED", "true").strip().lower())
    LOG.info("REFERENCE_DEMO_MODE | enabled=%s | quantity_unit=DEMO_PRICE_UNIT | broker_orders=false",
             os.getenv("V3_REFERENCE_DEMO_ENABLED", "false").strip().lower())
    LOG.info("INSTRUMENT_STRATEGY_MODE | enabled=%s | version=instrument_v1 | profiles=48 | broker_orders=false",
             os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED","false").lower())
    LOG.info("FAMILY_STRATEGY_MODE | enabled=%s | version=family_v2 | independent_of_legacy_direction=true | broker_orders=false",
             os.getenv("V3_FAMILY_STRATEGIES_ENABLED", "false").lower())
    feeds = configured_news_feeds()
    news_model = os.getenv(
        "NEWS_AI_MODEL", os.getenv("OPENAI_NEWS_MODEL", "gpt-5-mini"),
    )
    trade_model = os.getenv("OPENAI_TRADE_REVIEW_MODEL", "gpt-5")
    web_model = os.getenv("OPENAI_WEB_RESEARCH_MODEL", "gpt-5-mini")
    features_enabled = os.getenv("OPENAI_FEATURES_ENABLED", "false").lower() == "true"
    final_enabled = os.getenv("FINAL_AI_APPROVAL_ENABLED", "true").strip().lower() == "true"
    LOG.info("NEWS_SOURCE_STATUS | configured_feeds=%s | defaults_active=%s", len(feeds), str(bool(feeds)).lower())
    LOG.info(
        "OPENAI_STATUS | features_enabled=%s | mode=%s | key_present=%s | news_model=%s | trade_review_enabled=%s | "
        "trade_review_required=%s | trade_review_model=%s",
        str(features_enabled).lower(),
        "OPENAI_REVIEW" if features_enabled else "DETERMINISTIC_STRICT",
        str(bool(os.getenv("OPENAI_API_KEY", "").strip())).lower(), news_model,
        str(features_enabled and final_enabled and os.getenv("AI_TRADE_REVIEW_ENABLED", "true").lower() == "true").lower(),
        str(features_enabled and final_enabled and os.getenv("AI_TRADE_REVIEW_REQUIRED", "true").lower() == "true").lower(),
        trade_model,
    )
    LOG.info(
        "WEB_RESEARCH_STATUS | enabled=%s | required=%s | for_a=%s | for_a_plus=%s | cache_seconds=%s",
        str(features_enabled and final_enabled and os.getenv("AI_WEB_RESEARCH_ENABLED", "true").lower() == "true").lower(),
        str(features_enabled and final_enabled and os.getenv("AI_WEB_RESEARCH_REQUIRED", "true").lower() == "true").lower(),
        os.getenv("AI_WEB_RESEARCH_FOR_A", "false").lower(),
        os.getenv("AI_WEB_RESEARCH_FOR_A_PLUS", "true").lower(),
        os.getenv("AI_WEB_RESEARCH_CACHE_SEC", "1800"),
    )
    LOG.info(
        "HOLISTIC_AI_POLICY | review_min_confidence=%s | "
        "web_contradiction_min_confidence=%s | strict_confidence=%s | "
        "absolute_confidence_floor=%s | commodity_price_family_ratio=%s | "
        "soft_context_requires_ai=true | hard_math_override=false",
        os.getenv("AI_TRADE_REVIEW_MIN_CONFIDENCE", "60"),
        os.getenv("AI_WEB_CONTRADICTION_MIN_CONFIDENCE", "60"),
        os.getenv("STRICT_MIN_CONFIDENCE", "64"),
        os.getenv("STRICT_ABSOLUTE_MIN_CONFIDENCE", "55"),
        os.getenv("COMMODITY_MAX_PRICE_FAMILY_RATIO", "4.0"),
    )
    LOG.info(
        "OPENAI_GUARDRAILS | max_calls_per_scan=%s | news_max_calls_per_scan=%s | "
        "web_max_calls_per_scan=%s | trade_max_calls_per_scan=%s | "
        "max_calls_per_day=%s | max_input_tokens_per_day=%s | "
        "max_output_tokens_per_day=%s | news_input_reserve=%s | web_input_reserve=%s | "
        "trade_input_reserve=%s | web_search_context_size=%s | news_model=%s | "
        "web_model=%s | trade_model=%s",
        os.getenv("OPENAI_MAX_CALLS_PER_SCAN", "3"),
        os.getenv("NEWS_AI_MAX_CALLS_PER_SCAN", "1"),
        os.getenv("WEB_RESEARCH_MAX_CALLS_PER_SCAN", "1"),
        os.getenv("TRADE_AI_MAX_CALLS_PER_SCAN", "1"),
        os.getenv("OPENAI_MAX_CALLS_PER_DAY", "30"),
        os.getenv("OPENAI_MAX_INPUT_TOKENS_PER_DAY", "100000"),
        os.getenv("OPENAI_MAX_OUTPUT_TOKENS_PER_DAY", "30000"),
        os.getenv("OPENAI_NEWS_ESTIMATED_INPUT_RESERVE", "5000"),
        os.getenv("OPENAI_WEB_ESTIMATED_INPUT_RESERVE", "20000"),
        os.getenv("OPENAI_TRADE_ESTIMATED_INPUT_RESERVE", "15000"),
        os.getenv("OPENAI_WEB_SEARCH_CONTEXT_SIZE", "low"),
        news_model, web_model, trade_model,
    )
    usage_store = OpenAIUsageStore(_state_database_path())
    persistent = usage_store.persistent
    LOG.info(
        "OPENAI_BUDGET_PERSISTENCE | persistent=%s | backend=%s | warning=%s",
        str(persistent).lower(), usage_store.backend,
        "none" if persistent else "DAILY_LIMIT_RESETS_ON_PROCESS_RESTART",
    )


def _configure_logging() -> None:
    root = logging.getLogger()
    configured_level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").strip().upper(), logging.INFO)
    if not root.handlers:
        logging.basicConfig(
            level=configured_level,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
    # A dependency may install a handler before main() runs.  The old
    # conditional then left the root logger at WARNING and hid every INFO
    # startup diagnostic.  Always set the requested runtime level.
    root.setLevel(configured_level)


