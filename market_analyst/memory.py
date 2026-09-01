"""Local, auditable memory for analysis outcomes; no broker integration."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from contextlib import closing
from uuid import uuid4

from .models import MarketAnalysis, TradeAIReview


class AnalysisMemory:
    """Stores analysis context and manually-entered outcomes in SQLite."""

    def __init__(self, database_path: str | Path = "market_analyst.db") -> None:
        path = Path(database_path).expanduser()
        if not path.is_absolute():
            path = Path(__file__).resolve().parent.parent / path
        path = path.resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        self.database_path = str(path)
        self._initialize()

    def persistence_counts(self) -> dict[str, int]:
        with closing(sqlite3.connect(self.database_path)) as connection:
            signals = connection.execute(
                "SELECT COUNT(*) FROM analyses WHERE decision IN ('BUY','SELL')"
            ).fetchone()[0]
            realized = connection.execute(
                """SELECT COUNT(*) FROM signal_snapshots
                WHERE horizon='4h' AND outcome IN ('WIN','LOSS','BREAKEVEN')"""
            ).fetchone()[0]
        return {"signals_count": int(signals), "realized_count": int(realized)}

    def daily_signal_count(
        self, now: datetime, *, timezone_offset_hours: int = 3,
    ) -> int:
        """Count BUY/SELL analyses since local midnight for quota pacing."""
        offset = timedelta(hours=max(-12, min(14, timezone_offset_hours)))
        local_now = now.astimezone(UTC) + offset
        local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        since_utc = local_midnight - offset
        with closing(sqlite3.connect(self.database_path)) as connection:
            value = connection.execute(
                """SELECT COUNT(DISTINCT symbol || '|' || decision) FROM analyses
                WHERE decision IN ('BUY','SELL') AND created_at>=?
                AND (telegram_attempted=0 OR telegram_sent=1)""",
                (since_utc.isoformat(),),
            ).fetchone()[0]
        return int(value)

    def recent_ai_rejected_symbols(
        self, now: datetime, *, lookback_minutes: int = 90,
    ) -> set[str]:
        """Avoid selecting the same cached AI rejection every scan."""
        since = now.astimezone(UTC) - timedelta(minutes=max(5, lookback_minutes))
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                """SELECT DISTINCT symbol FROM trade_ai_reviews
                WHERE created_at>=? AND ai_verdict='REJECT'""",
                (since.isoformat(),),
            ).fetchall()
        return {str(row[0]) for row in rows}

    def record(self, analysis: MarketAnalysis) -> str:
        analysis_id = str(uuid4())
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO analyses
                (id, created_at, symbol, decision, confidence, regime, setup_quality, payload,
                ai_verdict,ai_confidence,ai_summary,ai_levels_plausible,
                ai_risk_acceptable,ai_model,ai_reviewed_at,
                web_research_status,web_research_summary,web_research_bias,
                web_research_confidence,web_research_sources_json,web_researched_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    analysis_id, analysis.created_at.isoformat(), analysis.asset,
                    analysis.decision.value, analysis.confidence, analysis.regime.value,
                    analysis.setup_quality.value,
                    json.dumps(asdict(analysis), default=str),
                    analysis.ai_review.verdict.value if analysis.ai_review else None,
                    analysis.ai_review.confidence if analysis.ai_review else None,
                    analysis.ai_review.summary if analysis.ai_review else None,
                    int(analysis.ai_review.levels_plausible) if analysis.ai_review else None,
                    int(analysis.ai_review.risk_acceptable) if analysis.ai_review else None,
                    analysis.ai_review.model if analysis.ai_review else None,
                    analysis.ai_review.reviewed_at.isoformat() if analysis.ai_review else None,
                    *_web_columns(analysis.web_research or (analysis.ai_review.web_research if analysis.ai_review else None)),
                ),
            )
        return analysis_id

    def record_ai_review(
        self,
        analysis: MarketAnalysis,
        review: TradeAIReview,
        *,
        analysis_id: str | None = None,
        final_decision: str | None = None,
    ) -> str:
        """Persist final-AI evidence for approved and rejected candidates."""
        review_id = str(uuid4())
        web_research = review.web_research or analysis.web_research
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO trade_ai_reviews
                (id,analysis_id,created_at,symbol,candidate_decision,final_decision,
                setup_quality,ai_verdict,ai_confidence,ai_summary,
                ai_levels_plausible,ai_risk_acceptable,ai_model,ai_reviewed_at,payload)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    review_id, analysis_id, analysis.created_at.isoformat(), analysis.asset,
                    analysis.decision.value, final_decision or analysis.decision.value,
                    analysis.setup_quality.value, review.verdict.value, review.confidence,
                    review.summary, int(review.levels_plausible), int(review.risk_acceptable),
                    review.model, review.reviewed_at.isoformat(),
                    json.dumps({"candidate": asdict(analysis), "review": asdict(review)}, default=str),
                ),
            )
            connection.execute(
                """UPDATE trade_ai_reviews SET
                web_research_status=?,web_research_summary=?,web_research_bias=?,
                web_research_confidence=?,web_research_sources_json=?,web_researched_at=?
                WHERE id=?""",
                (*_web_columns(web_research), review_id),
            )
        return review_id

    def record_delivery(
        self, analysis_id: str, *, attempted: bool, sent: bool,
        error_type: str | None = None, http_status: int | None = None,
        sent_at: datetime | None = None,
    ) -> None:
        """Persist Telegram delivery separately from the actionable analysis."""
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            updated = connection.execute(
                """UPDATE analyses SET telegram_attempted=?,telegram_sent=?,
                telegram_error_type=?,telegram_http_status=?,telegram_sent_at=?
                WHERE id=?""",
                (
                    int(attempted), int(sent), error_type, http_status,
                    sent_at.isoformat() if sent_at else None, analysis_id,
                ),
            ).rowcount
        if not updated:
            raise ValueError(f"Unknown analysis id: {analysis_id}")

    def record_signal_pipeline(
        self, created_at: datetime, pipeline: dict[str, int],
        quality_counts: dict[str, int],
    ) -> None:
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO signal_pipeline_scans
                (created_at,deterministic_actionable,ai_selected,trade_ai_approved,
                telegram_attempted,telegram_sent,telegram_failed,a_plus,a_quality,
                cooldown_pre_ai_skips,web_budget_blocks,trade_ai_budget_blocks)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    created_at.isoformat(), pipeline.get("deterministic_actionable", 0),
                    pipeline.get("ai_selected", 0), pipeline.get("trade_ai_approved", 0),
                    pipeline.get("telegram_attempted", 0), pipeline.get("telegram_sent", 0),
                    pipeline.get("telegram_failed", 0), quality_counts.get("A+", 0),
                    quality_counts.get("A", 0), pipeline.get("cooldown_pre_ai_skips", 0),
                    pipeline.get("web_budget_blocks", 0),
                    pipeline.get("trade_ai_budget_blocks", 0),
                ),
            )

    def signal_delivery_status(self, now: datetime) -> dict[str, int | str]:
        since = (now - timedelta(hours=24)).isoformat()
        with closing(sqlite3.connect(self.database_path)) as connection:
            row = connection.execute(
                """SELECT COUNT(*),COALESCE(SUM(deterministic_actionable),0),
                COALESCE(SUM(ai_selected),0),COALESCE(SUM(trade_ai_approved),0),
                COALESCE(SUM(cooldown_pre_ai_skips),0),
                COALESCE(SUM(web_budget_blocks),0),
                COALESCE(SUM(trade_ai_budget_blocks),0),
                COALESCE(SUM(telegram_failed),0),
                COALESCE(SUM(telegram_sent),0)
                FROM signal_pipeline_scans WHERE created_at>=?""",
                (since,),
            ).fetchone()
        scans, occurrences, selected, approved, cooldown_skips, web_blocks, trade_blocks, failed, sent = map(int, row)
        blockers = cooldown_skips + web_blocks + trade_blocks
        delivery_gap = occurrences > sent
        starved = (
            failed > 0
            or occurrences >= 2 and sent == 0
            or delivery_gap and blockers > 0
        )
        return {
            "scans": scans, "deterministic_occurrences": occurrences,
            "ai_selected": selected, "ai_approved": approved,
            "cooldown_pre_ai_skips": cooldown_skips,
            "web_budget_blocks": web_blocks,
            "trade_ai_budget_blocks": trade_blocks,
            "telegram_failed": failed, "telegram_sent": sent,
            "status": "WARNING" if starved else "NORMAL",
        }

    def signal_starvation_status(self, now: datetime) -> dict[str, int | str]:
        since = (now - timedelta(hours=24)).isoformat()
        with closing(sqlite3.connect(self.database_path)) as connection:
            row = connection.execute(
                """SELECT COUNT(*),COALESCE(SUM(deterministic_actionable),0),
                COALESCE(SUM(a_plus),0),COALESCE(SUM(a_quality),0),
                COALESCE(SUM(trade_ai_approved),0),COALESCE(SUM(telegram_sent),0)
                FROM signal_pipeline_scans WHERE created_at>=?""",
                (since,),
            ).fetchone()
        scans, actionable, a_plus, a_quality, approved, sent = map(int, row)
        return {
            "scans": scans, "deterministic_actionable": actionable,
            "A_plus": a_plus, "A": a_quality, "ai_approved": approved,
            "telegram_sent": sent,
            "status": "WARNING" if scans and actionable == 0 else "NORMAL",
        }

    def upsert_setup_watch(
        self, *, symbol: str, direction: str, setup_quality: str, confidence: int,
        invalidation: float, zone: dict[str, object], now: datetime,
        ttl_minutes: int = 90,
    ) -> None:
        """Persist an A/A+ opposing-zone setup without turning it into a signal."""
        expires_at = now + timedelta(minutes=max(15, ttl_minutes))
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO setup_watches
                (symbol,direction,created_at,updated_at,expires_at,setup_quality,
                confidence,invalidation,zone_label,zone_timeframe,zone_kind,
                zone_lower,zone_upper,status,outside_closes,last_candle_at,last_price)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'WATCHING',0,NULL,?)
                ON CONFLICT(symbol,direction) DO UPDATE SET
                updated_at=excluded.updated_at,expires_at=excluded.expires_at,
                setup_quality=excluded.setup_quality,confidence=excluded.confidence,
                invalidation=excluded.invalidation,zone_label=excluded.zone_label,
                zone_timeframe=excluded.zone_timeframe,zone_kind=excluded.zone_kind,
                zone_lower=excluded.zone_lower,zone_upper=excluded.zone_upper,
                status=CASE WHEN setup_watches.status='CONFIRMED' THEN 'CONFIRMED' ELSE 'WATCHING' END,
                last_price=excluded.last_price""",
                (
                    symbol, direction, now.isoformat(), now.isoformat(), expires_at.isoformat(),
                    setup_quality, int(confidence), float(invalidation),
                    str(zone.get("label", "Karşıt bölge")),
                    str(zone.get("timeframe", "HTF")), str(zone.get("kind", "unknown")),
                    float(zone["lower"]), float(zone["upper"]),
                    float(zone.get("reference_price", 0.0)),
                ),
            )

    def observe_setup_watches(
        self, symbol: str, *, candle_at: datetime, high: float, low: float,
        close: float, now: datetime,
    ) -> tuple[dict[str, object], ...]:
        """Advance watches from closed candles; return only confirmed watches."""
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                "UPDATE setup_watches SET status='EXPIRED',updated_at=? "
                "WHERE status IN ('WATCHING','BREAKOUT_SEEN','CONFIRMED') AND expires_at<?",
                (now.isoformat(), now.isoformat()),
            )
            rows = connection.execute(
                """SELECT direction,invalidation,zone_lower,zone_upper,status,
                outside_closes,last_candle_at,expires_at FROM setup_watches
                WHERE symbol=? AND status IN ('WATCHING','BREAKOUT_SEEN','CONFIRMED')""",
                (symbol,),
            ).fetchall()
            for direction, invalidation, lower, upper, status, outside, last_candle_at, _ in rows:
                if (direction == "BUY" and low <= invalidation) or (direction == "SELL" and high >= invalidation):
                    connection.execute(
                        "UPDATE setup_watches SET status='INVALIDATED',updated_at=?,last_price=? "
                        "WHERE symbol=? AND direction=?",
                        (now.isoformat(), close, symbol, direction),
                    )
                    continue
                if status == "CONFIRMED" or last_candle_at == candle_at.isoformat():
                    continue
                outside_now = close > upper if direction == "BUY" else close < lower
                prior_outside = int(outside or 0)
                next_outside = prior_outside + 1 if outside_now else prior_outside
                retest = (
                    prior_outside >= 1 and outside_now
                    and (low <= upper if direction == "BUY" else high >= lower)
                )
                next_status = (
                    "CONFIRMED" if next_outside >= 2 or retest
                    else "BREAKOUT_SEEN" if next_outside >= 1 else "WATCHING"
                )
                connection.execute(
                    """UPDATE setup_watches SET status=?,outside_closes=?,
                    last_candle_at=?,last_price=?,updated_at=?
                    WHERE symbol=? AND direction=?""",
                    (
                        next_status, next_outside, candle_at.isoformat(), close,
                        now.isoformat(), symbol, direction,
                    ),
                )
            confirmed = connection.execute(
                """SELECT direction,zone_lower,zone_upper,zone_timeframe,zone_kind,
                outside_closes,expires_at FROM setup_watches
                WHERE symbol=? AND status='CONFIRMED' AND expires_at>=?""",
                (symbol, now.isoformat()),
            ).fetchall()
        return tuple({
            "direction": row[0], "zone_lower": row[1], "zone_upper": row[2],
            "zone_timeframe": row[3], "zone_kind": row[4],
            "outside_closes": row[5], "expires_at": row[6],
        } for row in confirmed)

    def upsert_rr_retest_watch(
        self, *, symbol: str, direction: str, confidence: int,
        current_rr: float, minimum_rr: float, reference_price: float,
        stop_price: float, target_price: float, desired_entry: float,
        now: datetime, ttl_minutes: int = 180,
    ) -> None:
        """Persist a strong near-RR setup without weakening the RR gate."""
        expires_at = now + timedelta(minutes=max(15, ttl_minutes))
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO rr_retest_watches
                (symbol,direction,created_at,updated_at,expires_at,confidence,
                current_rr,minimum_rr,reference_price,stop_price,target_price,
                desired_entry,status,last_candle_at,last_price)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'WATCHING',NULL,?)
                ON CONFLICT(symbol,direction) DO UPDATE SET
                updated_at=excluded.updated_at,expires_at=excluded.expires_at,
                confidence=excluded.confidence,current_rr=excluded.current_rr,
                minimum_rr=excluded.minimum_rr,reference_price=excluded.reference_price,
                stop_price=excluded.stop_price,target_price=excluded.target_price,
                desired_entry=excluded.desired_entry,
                status=CASE WHEN rr_retest_watches.status='READY' THEN 'READY' ELSE 'WATCHING' END,
                last_price=excluded.last_price""",
                (
                    symbol, direction, now.isoformat(), now.isoformat(),
                    expires_at.isoformat(), int(confidence), float(current_rr),
                    float(minimum_rr), float(reference_price), float(stop_price),
                    float(target_price), float(desired_entry), float(reference_price),
                ),
            )

    def observe_rr_retest_watches(
        self, symbol: str, *, candle_at: datetime, high: float, low: float,
        close: float, now: datetime,
    ) -> tuple[dict[str, object], ...]:
        """Mark a watch ready only after a closed M5 candle reaches entry."""
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                "UPDATE rr_retest_watches SET status='EXPIRED',updated_at=? "
                "WHERE status IN ('WATCHING','READY') AND expires_at<?",
                (now.isoformat(), now.isoformat()),
            )
            rows = connection.execute(
                """SELECT direction,stop_price,target_price,desired_entry,status,
                last_candle_at FROM rr_retest_watches
                WHERE symbol=? AND status IN ('WATCHING','READY')""",
                (symbol,),
            ).fetchall()
            for direction, stop, target, desired, status, last_candle_at in rows:
                if status == "READY" or last_candle_at == candle_at.isoformat():
                    continue
                invalid = (
                    close <= stop or close >= target
                    if direction == "BUY"
                    else close >= stop or close <= target
                )
                reached = close <= desired if direction == "BUY" else close >= desired
                next_status = "INVALIDATED" if invalid else "READY" if reached else "WATCHING"
                connection.execute(
                    """UPDATE rr_retest_watches SET status=?,last_candle_at=?,
                    last_price=?,updated_at=? WHERE symbol=? AND direction=?""",
                    (
                        next_status, candle_at.isoformat(), float(close),
                        now.isoformat(), symbol, direction,
                    ),
                )
            ready = connection.execute(
                """SELECT direction,current_rr,minimum_rr,desired_entry,expires_at
                FROM rr_retest_watches
                WHERE symbol=? AND status='READY' AND expires_at>=?""",
                (symbol, now.isoformat()),
            ).fetchall()
        return tuple({
            "direction": row[0], "current_rr": row[1], "minimum_rr": row[2],
            "desired_entry": row[3], "expires_at": row[4],
        } for row in ready)

    def upsert_target_breakout_watch(
        self, *, symbol: str, direction: str, confidence: int,
        current_rr: float, minimum_rr: float, reference_price: float,
        stop_price: float, farther_target_price: float,
        zone_lower: float, zone_upper: float, zone_timeframe: str,
        zone_label: str, zone_kind: str, breakout_buffer: float,
        now: datetime, ttl_minutes: int = 180,
    ) -> None:
        """Persist one real target barrier pending closed-candle confirmation."""
        expires_at = now + timedelta(minutes=max(15, ttl_minutes))
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO target_breakout_watches
                (symbol,direction,created_at,updated_at,expires_at,confidence,
                current_rr,minimum_rr,reference_price,stop_price,
                farther_target_price,zone_lower,zone_upper,zone_timeframe,
                zone_label,zone_kind,breakout_buffer,status,outside_closes,
                breakout_confirmed_at,last_candle_at,last_price)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'WATCHING',0,NULL,NULL,?)
                ON CONFLICT(symbol,direction) DO UPDATE SET
                updated_at=excluded.updated_at,expires_at=excluded.expires_at,
                confidence=excluded.confidence,current_rr=excluded.current_rr,
                minimum_rr=excluded.minimum_rr,reference_price=excluded.reference_price,
                stop_price=excluded.stop_price,
                farther_target_price=excluded.farther_target_price,
                zone_lower=excluded.zone_lower,zone_upper=excluded.zone_upper,
                zone_timeframe=excluded.zone_timeframe,zone_label=excluded.zone_label,
                zone_kind=excluded.zone_kind,breakout_buffer=excluded.breakout_buffer,
                status=CASE WHEN
                    target_breakout_watches.zone_lower=excluded.zone_lower AND
                    target_breakout_watches.zone_upper=excluded.zone_upper AND
                    target_breakout_watches.status='READY'
                    THEN 'READY' ELSE 'WATCHING' END,
                outside_closes=CASE WHEN
                    target_breakout_watches.zone_lower=excluded.zone_lower AND
                    target_breakout_watches.zone_upper=excluded.zone_upper
                    THEN target_breakout_watches.outside_closes ELSE 0 END,
                breakout_confirmed_at=CASE WHEN
                    target_breakout_watches.zone_lower=excluded.zone_lower AND
                    target_breakout_watches.zone_upper=excluded.zone_upper
                    THEN target_breakout_watches.breakout_confirmed_at ELSE NULL END,
                last_candle_at=CASE WHEN
                    target_breakout_watches.zone_lower=excluded.zone_lower AND
                    target_breakout_watches.zone_upper=excluded.zone_upper
                    THEN target_breakout_watches.last_candle_at ELSE NULL END,
                last_price=excluded.last_price""",
                (
                    symbol, direction, now.isoformat(), now.isoformat(),
                    expires_at.isoformat(), int(confidence), float(current_rr),
                    float(minimum_rr), float(reference_price), float(stop_price),
                    float(farther_target_price), float(zone_lower), float(zone_upper),
                    zone_timeframe, zone_label, zone_kind, float(breakout_buffer),
                    float(reference_price),
                ),
            )

    def observe_target_breakout_watches(
        self, symbol: str, *, candle_at: datetime, high: float, low: float,
        close: float, now: datetime,
    ) -> tuple[dict[str, object], ...]:
        """Require two buffered closes and a later, holding retest."""
        active = ("WATCHING", "BREAKOUT_SEEN", "BREAKOUT_CONFIRMED", "READY")
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            placeholders = ",".join("?" for _ in active)
            connection.execute(
                f"UPDATE target_breakout_watches SET status='EXPIRED',updated_at=? "
                f"WHERE status IN ({placeholders}) AND expires_at<?",
                (now.isoformat(), *active, now.isoformat()),
            )
            rows = connection.execute(
                f"""SELECT direction,stop_price,farther_target_price,zone_lower,
                zone_upper,zone_timeframe,zone_kind,breakout_buffer,status,
                outside_closes,breakout_confirmed_at,last_candle_at
                FROM target_breakout_watches WHERE symbol=?
                AND status IN ({placeholders})""",
                (symbol, *active),
            ).fetchall()
            for (
                direction, stop, farther_target, lower, upper, timeframe, kind,
                buffer, status, outside_closes, confirmed_at, last_candle_at,
            ) in rows:
                if last_candle_at == candle_at.isoformat():
                    continue
                invalid = (
                    close <= stop or close >= farther_target
                    if direction == "BUY"
                    else close >= stop or close <= farther_target
                )
                wrong_side = (
                    close < lower if direction == "BUY" else close > upper
                )
                outside = (
                    close > upper + buffer
                    if direction == "BUY" else close < lower - buffer
                )
                next_status = status
                next_outside = int(outside_closes or 0)
                next_confirmed_at = confirmed_at
                if invalid or status in {"BREAKOUT_CONFIRMED", "READY"} and wrong_side:
                    next_status = "INVALIDATED"
                elif status == "READY":
                    next_status = "READY"
                elif status == "BREAKOUT_CONFIRMED":
                    retest = (
                        low <= upper + buffer and close > upper
                        if direction == "BUY"
                        else high >= lower - buffer and close < lower
                    )
                    next_status = "READY" if retest else "BREAKOUT_CONFIRMED"
                else:
                    next_outside = next_outside + 1 if outside else 0
                    if next_outside >= 2:
                        next_status = "BREAKOUT_CONFIRMED"
                        next_confirmed_at = candle_at.isoformat()
                    elif next_outside == 1:
                        next_status = "BREAKOUT_SEEN"
                    else:
                        next_status = "WATCHING"
                connection.execute(
                    """UPDATE target_breakout_watches SET status=?,
                    outside_closes=?,breakout_confirmed_at=?,last_candle_at=?,
                    last_price=?,updated_at=? WHERE symbol=? AND direction=?""",
                    (
                        next_status, next_outside, next_confirmed_at,
                        candle_at.isoformat(), float(close), now.isoformat(),
                        symbol, direction,
                    ),
                )
            ready = connection.execute(
                """SELECT direction,zone_lower,zone_upper,zone_timeframe,
                zone_kind,farther_target_price,minimum_rr,expires_at
                FROM target_breakout_watches
                WHERE symbol=? AND status='READY' AND expires_at>=?""",
                (symbol, now.isoformat()),
            ).fetchall()
        return tuple({
            "direction": row[0], "zone_lower": row[1], "zone_upper": row[2],
            "zone_timeframe": row[3], "zone_kind": row[4],
            "farther_target_price": row[5], "minimum_rr": row[6],
            "expires_at": row[7],
        } for row in ready)

    def record_outcome(self, analysis_id: str, outcome: str, r_multiple: float | None = None) -> None:
        if outcome not in {"WIN", "LOSS", "BREAKEVEN", "INVALIDATED", "SKIPPED"}:
            raise ValueError("Unsupported manual outcome.")
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            updated = connection.execute(
                "UPDATE analyses SET outcome = ?, r_multiple = ? WHERE id = ?",
                (outcome, r_multiple, analysis_id),
            ).rowcount
        if not updated:
            raise ValueError(f"Unknown analysis id: {analysis_id}")

    def record_signal_snapshot(self, analysis_id: str, horizon: str, *, price: float, max_favorable_excursion: float, max_adverse_excursion: float, tp1_hit: bool, tp2_hit: bool, sl_hit: bool, outcome: str) -> None:
        if horizon not in {"15m", "1h", "4h"}:
            raise ValueError("Signal snapshot horizon must be 15m, 1h, or 4h.")
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            if not connection.execute("SELECT 1 FROM analyses WHERE id=?", (analysis_id,)).fetchone():
                raise ValueError(f"Unknown analysis id: {analysis_id}")
            connection.execute(
                """INSERT INTO signal_snapshots(analysis_id,horizon,price,max_favorable_excursion,max_adverse_excursion,tp1_hit,tp2_hit,sl_hit,outcome,evaluated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(analysis_id,horizon) DO UPDATE SET price=excluded.price,max_favorable_excursion=excluded.max_favorable_excursion,max_adverse_excursion=excluded.max_adverse_excursion,tp1_hit=excluded.tp1_hit,tp2_hit=excluded.tp2_hit,sl_hit=excluded.sl_hit,outcome=excluded.outcome,evaluated_at=excluded.evaluated_at""",
                (
                    analysis_id, horizon, price, max_favorable_excursion,
                    max_adverse_excursion, int(tp1_hit), int(tp2_hit),
                    int(sl_hit), outcome, datetime.now(UTC).isoformat(),
                ),
            )

    def register_pending_signal(self, analysis_id: str, analysis: MarketAnalysis) -> None:
        idea = analysis.trade_idea
        if analysis.decision.value not in {"BUY", "SELL"} or idea is None:
            raise ValueError("Only actionable analyses can be registered as pending signals.")
        targets = tuple(idea.targets)
        live = analysis.review_context.get("live_execution", {}) if isinstance(analysis.review_context, dict) else {}
        live = live if isinstance(live, dict) else {}
        live_fill = _finite_number(live.get("fill_price"))
        entry = live_fill if live_fill is not None else (idea.entry_low + idea.entry_high) / 2
        activated_at = analysis.created_at.isoformat() if live_fill is not None else None
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT OR IGNORE INTO pending_signals
                (analysis_id,symbol,decision,created_at,entry,entry_low,entry_high,
                activated_at,entry_source,invalidation,tp1,tp2)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    analysis_id, analysis.asset, analysis.decision.value, analysis.created_at.isoformat(),
                    entry, idea.entry_low, idea.entry_high, activated_at,
                    "IG_LIVE_FILL" if live_fill is not None else "ENTRY_ZONE",
                    idea.invalidation,
                    targets[0], targets[1] if len(targets) > 1 else None,
                ),
            )

    def due_signal_horizons(self, symbol: str, now: datetime) -> tuple[dict[str, object], ...]:
        horizons = (("15m", timedelta(minutes=15)), ("1h", timedelta(hours=1)), ("4h", timedelta(hours=4)))
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                """SELECT p.analysis_id,p.decision,p.created_at,p.entry,p.invalidation,p.tp1,p.tp2,
                s.horizon,COALESCE(p.entry_low,p.entry),COALESCE(p.entry_high,p.entry),
                p.activated_at,p.entry_source
                FROM pending_signals p LEFT JOIN signal_snapshots s ON s.analysis_id=p.analysis_id
                WHERE p.symbol=?""",
                (symbol,),
            ).fetchall()
        grouped: dict[str, dict[str, object]] = {}
        completed: dict[str, set[str]] = {}
        for analysis_id, decision, created_at, entry, invalidation, tp1, tp2, completed_horizon, entry_low, entry_high, activated_at, entry_source in rows:
            grouped[analysis_id] = {
                "analysis_id": analysis_id, "decision": decision,
                "created_at": datetime.fromisoformat(created_at), "entry": entry,
                "invalidation": invalidation, "tp1": tp1, "tp2": tp2,
                "entry_low": entry_low, "entry_high": entry_high,
                "activated_at": datetime.fromisoformat(activated_at) if activated_at else None,
                "entry_source": entry_source or "ENTRY_ZONE",
            }
            if completed_horizon:
                completed.setdefault(analysis_id, set()).add(completed_horizon)
        due: list[dict[str, object]] = []
        for analysis_id, signal in grouped.items():
            created_at = signal["created_at"]
            for horizon, duration in horizons:
                due_at = created_at + duration
                if horizon not in completed.get(analysis_id, set()) and now >= due_at:
                    due.append({**signal, "horizon": horizon, "due_at": due_at})
        return tuple(due)

    def mark_pending_activated(
        self, analysis_id: str, activated_at: datetime, *, entry: float | None = None,
    ) -> None:
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            if entry is None:
                connection.execute(
                    "UPDATE pending_signals SET activated_at=? WHERE analysis_id=?",
                    (activated_at.isoformat(), analysis_id),
                )
            else:
                connection.execute(
                    "UPDATE pending_signals SET activated_at=?,entry=? WHERE analysis_id=?",
                    (activated_at.isoformat(), float(entry), analysis_id),
                )

    def consecutive_realized_losses(
        self, *, limit: int = 20, now: datetime | None = None,
        pause_hours: float | None = None,
    ) -> int:
        """Return the active 4h loss streak with an automatic recovery pause."""
        now = (now or datetime.now(UTC)).astimezone(UTC)
        if pause_hours is None:
            try:
                import os
                pause_hours = float(os.getenv("LOSS_STREAK_PAUSE_HOURS", "12"))
            except ValueError:
                pause_hours = 12.0
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                """SELECT s.outcome,COALESCE(s.evaluated_at,a.created_at)
                FROM signal_snapshots s
                JOIN analyses a ON a.id=s.analysis_id
                WHERE s.horizon='4h' AND s.outcome IN ('WIN','LOSS','BREAKEVEN')
                ORDER BY a.created_at DESC,s.rowid DESC LIMIT ?""",
                (max(1, int(limit)),),
            ).fetchall()
        if rows:
            latest = datetime.fromisoformat(rows[0][1])
            latest = latest.replace(tzinfo=UTC) if latest.tzinfo is None else latest.astimezone(UTC)
            if now - latest >= timedelta(hours=max(0.0, float(pause_hours))):
                return 0
        streak = 0
        for outcome, _evaluated_at in rows:
            if outcome != "LOSS":
                break
            streak += 1
        return streak

    def confluence_statistics(self, symbol: str, regime: str) -> dict[str, float | int]:
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                """SELECT s.tp1_hit,s.tp2_hit,s.sl_hit,s.max_favorable_excursion,s.max_adverse_excursion FROM signal_snapshots s JOIN analyses a ON a.id=s.analysis_id WHERE a.symbol=? AND a.regime=? AND s.horizon='4h'""",
                (symbol, regime),
            ).fetchall()
        count = len(rows)
        return {"sample_size": count, "tp1_hit_rate": round(sum(row[0] for row in rows) / count * 100, 2) if count else 0.0, "tp2_hit_rate": round(sum(row[1] for row in rows) / count * 100, 2) if count else 0.0, "sl_hit_rate": round(sum(row[2] for row in rows) / count * 100, 2) if count else 0.0, "average_mfe": round(sum(row[3] for row in rows) / count, 4) if count else 0.0, "average_mae": round(sum(row[4] for row in rows) / count, 4) if count else 0.0}

    def condition_statistics(self, symbol: str, decision: str | None = None) -> dict[str, float | int]:
        query = "SELECT outcome, r_multiple FROM analyses WHERE symbol = ? AND outcome IS NOT NULL"
        params: list[str] = [symbol]
        if decision:
            query += " AND decision = ?"
            params.append(decision)
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(query, params).fetchall()
        resolved = [row for row in rows if row[0] in {"WIN", "LOSS", "BREAKEVEN"}]
        wins = sum(1 for outcome, _ in resolved if outcome == "WIN")
        average_r = sum(value or 0 for _, value in resolved) / len(resolved) if resolved else 0.0
        return {"sample_size": len(resolved), "win_rate": round(wins / len(resolved) * 100, 2) if resolved else 0.0, "average_r": round(average_r, 2)}

    def signal_rate(self, days: int, now: datetime) -> dict[str, int]:
        """Observable signal counts only; never consulted by decision logic."""
        since = now - timedelta(days=max(1, days))
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                "SELECT decision,setup_quality FROM analyses WHERE created_at>=? AND decision IN ('BUY','SELL')",
                (since.isoformat(),),
            ).fetchall()
        result = {"BUY": 0, "SELL": 0, "actionable": len(rows), "A+": 0, "A": 0}
        for decision, quality in rows:
            result[decision] += 1
            if quality in {"A+", "A"}:
                result[quality] += 1
        return result

    def realized_winrate_report(
        self,
        windows: tuple[int, ...] = (50, 100, 200),
        *,
        warning_threshold: float = 60.0,
    ) -> tuple[dict[str, object], ...]:
        """Report rolling realized 4h outcomes without affecting decisions.

        The final 4h signal snapshot is the realized outcome used here. Earlier
        15m/1h observations and unresolved signals are deliberately excluded.
        """
        normalized_windows = tuple(sorted({int(window) for window in windows if int(window) > 0}))
        if not normalized_windows:
            return ()
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                """SELECT a.setup_quality,s.outcome
                FROM signal_snapshots s
                JOIN analyses a ON a.id=s.analysis_id
                WHERE s.horizon='4h' AND s.outcome IN ('WIN','LOSS','BREAKEVEN')
                ORDER BY a.created_at DESC,s.rowid DESC
                LIMIT ?""",
                (max(normalized_windows),),
            ).fetchall()

        reports: list[dict[str, object]] = []
        for window in normalized_windows:
            sample = rows[:window]
            overall = _realized_segment(sample)
            a_plus = _realized_segment([row for row in sample if row[0] == "A+"])
            a_quality = _realized_segment([row for row in sample if row[0] == "A"])
            warnings = tuple(
                segment
                for segment, metrics in (("A+", a_plus), ("A", a_quality))
                if metrics["sample_size"] and metrics["win_rate"] < warning_threshold
            )
            reports.append({
                "window": window,
                "sample_size": len(sample),
                "complete": len(sample) == window,
                "overall": overall,
                "A+": a_plus,
                "A": a_quality,
                "warning_threshold": warning_threshold,
                "warnings": warnings,
            })
        return tuple(reports)

    def _initialize(self) -> None:
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS analyses (
                id TEXT PRIMARY KEY, created_at TEXT NOT NULL, symbol TEXT NOT NULL,
                decision TEXT NOT NULL, confidence INTEGER NOT NULL, regime TEXT NOT NULL,
                setup_quality TEXT NOT NULL DEFAULT 'B', payload TEXT NOT NULL,
                outcome TEXT, r_multiple REAL)"""
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(analyses)").fetchall()}
            if "setup_quality" not in columns:
                connection.execute("ALTER TABLE analyses ADD COLUMN setup_quality TEXT NOT NULL DEFAULT 'B'")
            ai_columns = {
                "ai_verdict": "TEXT", "ai_confidence": "INTEGER",
                "ai_summary": "TEXT", "ai_levels_plausible": "INTEGER",
                "ai_risk_acceptable": "INTEGER", "ai_model": "TEXT",
                "ai_reviewed_at": "TEXT",
                "web_research_status": "TEXT", "web_research_summary": "TEXT",
                "web_research_bias": "TEXT", "web_research_confidence": "INTEGER",
                "web_research_sources_json": "TEXT", "web_researched_at": "TEXT",
                "telegram_attempted": "INTEGER NOT NULL DEFAULT 0",
                "telegram_sent": "INTEGER NOT NULL DEFAULT 0",
                "telegram_error_type": "TEXT", "telegram_http_status": "INTEGER",
                "telegram_sent_at": "TEXT",
            }
            for name, column_type in ai_columns.items():
                if name not in columns:
                    connection.execute(f"ALTER TABLE analyses ADD COLUMN {name} {column_type}")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS signal_snapshots (
                analysis_id TEXT NOT NULL,horizon TEXT NOT NULL,price REAL NOT NULL,max_favorable_excursion REAL NOT NULL,max_adverse_excursion REAL NOT NULL,tp1_hit INTEGER NOT NULL,tp2_hit INTEGER NOT NULL,sl_hit INTEGER NOT NULL,outcome TEXT NOT NULL,evaluated_at TEXT,PRIMARY KEY(analysis_id,horizon),FOREIGN KEY(analysis_id) REFERENCES analyses(id))"""
            )
            snapshot_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(signal_snapshots)")
            }
            if "evaluated_at" not in snapshot_columns:
                connection.execute("ALTER TABLE signal_snapshots ADD COLUMN evaluated_at TEXT")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS pending_signals (
                analysis_id TEXT PRIMARY KEY,symbol TEXT NOT NULL,decision TEXT NOT NULL,
                created_at TEXT NOT NULL,entry REAL NOT NULL,invalidation REAL NOT NULL,
                tp1 REAL NOT NULL,tp2 REAL,entry_low REAL,entry_high REAL,
                activated_at TEXT,entry_source TEXT,
                FOREIGN KEY(analysis_id) REFERENCES analyses(id))"""
            )
            pending_columns = {
                row[1] for row in connection.execute("PRAGMA table_info(pending_signals)")
            }
            for name, column_type in {
                "entry_low": "REAL", "entry_high": "REAL",
                "activated_at": "TEXT", "entry_source": "TEXT",
            }.items():
                if name not in pending_columns:
                    connection.execute(f"ALTER TABLE pending_signals ADD COLUMN {name} {column_type}")
            connection.execute(
                """CREATE TABLE IF NOT EXISTS trade_ai_reviews (
                id TEXT PRIMARY KEY,analysis_id TEXT,created_at TEXT NOT NULL,
                symbol TEXT NOT NULL,candidate_decision TEXT NOT NULL,
                final_decision TEXT NOT NULL,setup_quality TEXT NOT NULL,
                ai_verdict TEXT NOT NULL,ai_confidence INTEGER NOT NULL,
                ai_summary TEXT NOT NULL,ai_levels_plausible INTEGER NOT NULL,
                ai_risk_acceptable INTEGER NOT NULL,ai_model TEXT NOT NULL,
                ai_reviewed_at TEXT NOT NULL,payload TEXT NOT NULL,
                web_research_status TEXT,web_research_summary TEXT,
                web_research_bias TEXT,web_research_confidence INTEGER,
                web_research_sources_json TEXT,web_researched_at TEXT,
                FOREIGN KEY(analysis_id) REFERENCES analyses(id))"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS signal_pipeline_scans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,created_at TEXT NOT NULL,
                deterministic_actionable INTEGER NOT NULL,ai_selected INTEGER NOT NULL,
                trade_ai_approved INTEGER NOT NULL,telegram_attempted INTEGER NOT NULL,
                telegram_sent INTEGER NOT NULL,telegram_failed INTEGER NOT NULL,
                a_plus INTEGER NOT NULL,a_quality INTEGER NOT NULL,
                cooldown_pre_ai_skips INTEGER NOT NULL DEFAULT 0,
                web_budget_blocks INTEGER NOT NULL DEFAULT 0,
                trade_ai_budget_blocks INTEGER NOT NULL DEFAULT 0)"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS signal_pipeline_scans_created_at "
                "ON signal_pipeline_scans(created_at)"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS setup_watches (
                symbol TEXT NOT NULL,direction TEXT NOT NULL,created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,expires_at TEXT NOT NULL,
                setup_quality TEXT NOT NULL,confidence INTEGER NOT NULL,
                invalidation REAL NOT NULL,zone_label TEXT NOT NULL,
                zone_timeframe TEXT NOT NULL,zone_kind TEXT NOT NULL,
                zone_lower REAL NOT NULL,zone_upper REAL NOT NULL,status TEXT NOT NULL,
                outside_closes INTEGER NOT NULL DEFAULT 0,last_candle_at TEXT,
                last_price REAL,PRIMARY KEY(symbol,direction))"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS setup_watches_status_expires "
                "ON setup_watches(status,expires_at)"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS rr_retest_watches (
                symbol TEXT NOT NULL,direction TEXT NOT NULL,created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,expires_at TEXT NOT NULL,
                confidence INTEGER NOT NULL,current_rr REAL NOT NULL,
                minimum_rr REAL NOT NULL,reference_price REAL NOT NULL,
                stop_price REAL NOT NULL,target_price REAL NOT NULL,
                desired_entry REAL NOT NULL,status TEXT NOT NULL,
                last_candle_at TEXT,last_price REAL,
                PRIMARY KEY(symbol,direction))"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS rr_retest_watches_status_expires "
                "ON rr_retest_watches(status,expires_at)"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS target_breakout_watches (
                symbol TEXT NOT NULL,direction TEXT NOT NULL,created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,expires_at TEXT NOT NULL,
                confidence INTEGER NOT NULL,current_rr REAL NOT NULL,
                minimum_rr REAL NOT NULL,reference_price REAL NOT NULL,
                stop_price REAL NOT NULL,farther_target_price REAL NOT NULL,
                zone_lower REAL NOT NULL,zone_upper REAL NOT NULL,
                zone_timeframe TEXT NOT NULL,zone_label TEXT NOT NULL,
                zone_kind TEXT NOT NULL,breakout_buffer REAL NOT NULL,
                status TEXT NOT NULL,outside_closes INTEGER NOT NULL DEFAULT 0,
                breakout_confirmed_at TEXT,last_candle_at TEXT,last_price REAL,
                PRIMARY KEY(symbol,direction))"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS target_breakout_watches_status_expires "
                "ON target_breakout_watches(status,expires_at)"
            )
            pipeline_columns = {
                row[1] for row in connection.execute(
                    "PRAGMA table_info(signal_pipeline_scans)"
                )
            }
            for name in (
                "cooldown_pre_ai_skips", "web_budget_blocks",
                "trade_ai_budget_blocks",
            ):
                if name not in pipeline_columns:
                    connection.execute(
                        f"ALTER TABLE signal_pipeline_scans ADD COLUMN {name} "
                        "INTEGER NOT NULL DEFAULT 0"
                    )
            review_columns = {row[1] for row in connection.execute("PRAGMA table_info(trade_ai_reviews)")}
            for name, column_type in {
                "web_research_status": "TEXT", "web_research_summary": "TEXT",
                "web_research_bias": "TEXT", "web_research_confidence": "INTEGER",
                "web_research_sources_json": "TEXT", "web_researched_at": "TEXT",
            }.items():
                if name not in review_columns:
                    connection.execute(f"ALTER TABLE trade_ai_reviews ADD COLUMN {name} {column_type}")


def _realized_segment(rows) -> dict[str, float | int | None]:
    count = len(rows)
    wins = sum(1 for _, outcome in rows if outcome == "WIN")
    return {
        "sample_size": count,
        "wins": wins,
        "win_rate": round(wins / count * 100, 2) if count else None,
    }


def _finite_number(value) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result == result and abs(result) != float("inf") else None


def _web_columns(research) -> tuple[object, ...]:
    if research is None:
        return (None, None, None, None, None, None)
    return (
        research.status.value, research.summary, research.overall_web_bias.value,
        research.confidence,
        json.dumps([asdict(item) for item in research.source_items], default=str, ensure_ascii=False),
        research.researched_at.isoformat(),
    )
