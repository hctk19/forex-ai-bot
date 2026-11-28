"""Local, auditable memory for analysis outcomes; no broker integration."""

from __future__ import annotations

import csv
import json
from .storage_codec import loads as stored_json_loads, dumps as stored_json_dumps
import os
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
        configured_journal = os.getenv("SENT_TRADE_JOURNAL_PATH", "").strip()
        journal_path = Path(configured_journal).expanduser() if configured_journal else path.parent / "sent_trade_journal.csv"
        if not journal_path.is_absolute():
            journal_path = path.parent / journal_path
        self.trade_journal_path = str(journal_path.resolve())
        self._initialize()

    def export_sent_trade_journal(self) -> Path:
        """Export only confirmed Telegram signals to one human-editable CSV.

        The automatic columns are rebuilt from SQLite. Manually entered execution
        fields are preserved by signal id, because a Telegram signal is not proof
        that the user actually opened a broker position.
        """
        destination = Path(self.trade_journal_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        manual_columns = (
            "gercek_islem_acildi", "gercek_lot", "gercek_giris",
            "gercek_cikis", "gercek_pnl_usd", "bakiye_usd", "kullanici_notu",
        )
        preserved: dict[str, dict[str, str]] = {}
        if destination.is_file():
            with destination.open("r", newline="", encoding="utf-8-sig") as handle:
                reader = csv.DictReader(handle)
                if reader.fieldnames and "sinyal_id" in reader.fieldnames:
                    for row in reader:
                        signal_id = str(row.get("sinyal_id") or "").strip()
                        if signal_id:
                            preserved[signal_id] = {
                                name: str(row.get(name) or "") for name in manual_columns
                            }

        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                """SELECT a.id,a.created_at,a.telegram_sent_at,a.symbol,a.decision,
                a.confidence,a.regime,a.setup_quality,a.ai_verdict,a.payload,
                a.outcome,a.r_multiple,p.entry,p.entry_low,p.entry_high,
                p.entry_source,p.invalidation,p.tp1,p.tp2,p.activated_at
                FROM analyses a JOIN pending_signals p ON p.analysis_id=a.id
                WHERE a.telegram_sent=1
                ORDER BY COALESCE(a.telegram_sent_at,a.created_at),a.id"""
            ).fetchall()
            snapshots = connection.execute(
                """SELECT s.analysis_id,s.horizon,s.outcome
                FROM signal_snapshots s JOIN analyses a ON a.id=s.analysis_id
                WHERE a.telegram_sent=1"""
            ).fetchall()
        horizon_outcomes = {
            (str(analysis_id), str(horizon)): str(outcome)
            for analysis_id, horizon, outcome in snapshots
        }
        headers = (
            "sinyal_id", "telegram_gonderim_zamani", "sinyal_zamani", "sembol",
            "yon", "kalite", "guven", "rejim", "zorunlu_kota_sinyali",
            "ai_karari", "giris_alt", "giris_ust", "takip_girisi",
            "giris_kaynagi", "stop", "tp1", "tp2", "rr_tp1", "tetiklendi",
            "sonuc_15dk", "sonuc_1s", "sonuc_4s", "nihai_sonuc",
            "r_katsayisi", *manual_columns,
        )
        export_rows: list[dict[str, object]] = []
        for row in rows:
            (
                signal_id, created_at, sent_at, symbol, decision, confidence,
                regime, quality, ai_verdict, payload_json, outcome, r_multiple,
                entry, entry_low, entry_high, entry_source, stop, tp1, tp2,
                activated_at,
            ) = row
            try:
                payload = stored_json_loads(payload_json)
            except (TypeError, ValueError, json.JSONDecodeError):
                payload = {}
            context = payload.get("review_context", {}) if isinstance(payload, dict) else {}
            context = context if isinstance(context, dict) else {}
            risk = abs(float(entry) - float(stop))
            rr_tp1 = abs(float(tp1) - float(entry)) / risk if risk else None
            item: dict[str, object] = {
                "sinyal_id": signal_id,
                "telegram_gonderim_zamani": sent_at or "",
                "sinyal_zamani": created_at,
                "sembol": symbol,
                "yon": decision,
                "kalite": quality,
                "guven": confidence,
                "rejim": regime,
                "zorunlu_kota_sinyali": "EVET" if context.get("forced_daily_quota") is True else "HAYIR",
                "ai_karari": ai_verdict or "YOK",
                "giris_alt": entry_low,
                "giris_ust": entry_high,
                "takip_girisi": entry,
                "giris_kaynagi": entry_source,
                "stop": stop,
                "tp1": tp1,
                "tp2": "" if tp2 is None else tp2,
                "rr_tp1": "" if rr_tp1 is None else round(rr_tp1, 4),
                "tetiklendi": "EVET" if activated_at else "HAYIR",
                "sonuc_15dk": horizon_outcomes.get((str(signal_id), "15m"), "BEKLIYOR"),
                "sonuc_1s": horizon_outcomes.get((str(signal_id), "1h"), "BEKLIYOR"),
                "sonuc_4s": horizon_outcomes.get((str(signal_id), "4h"), "BEKLIYOR"),
                "nihai_sonuc": outcome or "BEKLIYOR",
                "r_katsayisi": "" if r_multiple is None else r_multiple,
            }
            item.update(preserved.get(str(signal_id), {name: "" for name in manual_columns}))
            export_rows.append(item)

        temporary = destination.with_name(f".{destination.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("w", newline="", encoding="utf-8-sig") as handle:
                writer = csv.DictWriter(handle, fieldnames=headers)
                writer.writeheader()
                writer.writerows(export_rows)
            os.replace(temporary, destination)
        finally:
            if temporary.exists():
                temporary.unlink()
        return destination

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

    def recent_ai_rejection_matches(
        self, analysis: MarketAnalysis, *, now: datetime,
        lookback_minutes: int = 90, atr_tolerance: float = 0.75,
    ) -> bool:
        """Suppress only a materially unchanged recent AI rejection.

        A fresh review is unlocked by a meaningful reference/stop move, a
        >=5-point confidence change, confirmation-tier change, or a changed
        structure/price-action signature (BOS, sweep, retest, breakout, etc.).
        """
        since = now.astimezone(UTC) - timedelta(minutes=max(5, int(lookback_minutes)))
        validation = analysis.trade_plan_validation
        idea = analysis.trade_idea
        if validation is None or idea is None:
            return False
        try:
            current_reference = float(validation.reference_price)
            current_atr = max(1e-12, float(validation.setup_atr))
            current_stop = float(idea.invalidation)
        except (TypeError, ValueError):
            return False
        current_context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
        current_tier = str(current_context.get("confirmation_tier") or "")
        current_signature = _ai_setup_change_signature(current_context)
        ref_tol = max(0.10, min(3.0, float(atr_tolerance)))
        try:
            stop_tol = max(0.05, min(2.0, float(os.getenv("AI_REJECTION_DEDUP_STOP_ATR", "0.20"))))
            conf_delta = max(1, min(25, int(os.getenv("AI_REJECTION_DEDUP_CONFIDENCE_DELTA", "5"))))
        except ValueError:
            stop_tol, conf_delta = 0.20, 5
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                """SELECT payload FROM trade_ai_reviews
                WHERE created_at>=? AND symbol=? AND candidate_decision=?
                AND ai_verdict='REJECT' ORDER BY created_at DESC LIMIT 8""",
                (since.isoformat(), analysis.asset, analysis.decision.value),
            ).fetchall()
        for row in rows:
            try:
                payload = stored_json_loads(row[0])
                candidate = payload.get("candidate", {})
                previous_validation = candidate.get("trade_plan_validation") or {}
                previous_idea = candidate.get("trade_idea") or {}
                previous_context = candidate.get("review_context") or {}
                previous_reference = float(previous_validation.get("reference_price"))
                previous_atr = float(previous_validation.get("setup_atr") or current_atr)
                previous_stop = float(previous_idea.get("invalidation"))
                previous_confidence = int(candidate.get("confidence") or 0)
                previous_tier = str(previous_context.get("confirmation_tier") or "")
                previous_signature = _ai_setup_change_signature(previous_context)
            except (TypeError, ValueError, json.JSONDecodeError, AttributeError):
                continue
            scale = max(current_atr, previous_atr, 1e-12)
            materially_changed = any((
                abs(current_reference - previous_reference) > 0.25 * scale,
                abs(current_stop - previous_stop) > stop_tol * scale,
                abs(int(analysis.confidence) - previous_confidence) >= conf_delta,
                current_tier != previous_tier,
                current_signature != previous_signature,
            ))
            if materially_changed:
                continue
            if abs(current_reference - previous_reference) <= ref_tol * scale:
                return True
        return False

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
                    stored_json_dumps(asdict(analysis), default=str),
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
                    stored_json_dumps({"candidate": asdict(analysis), "review": asdict(review)}, default=str),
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

    def record_no_signal_scan(
        self, created_at: datetime, *, assets: int, telegram_sent: int,
        payload: dict[str, object],
    ) -> None:
        """Persist one scan's diagnostic evidence for the four-hour report."""
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO no_signal_scan_diagnostics
                (created_at,assets,telegram_sent,payload) VALUES(?,?,?,?)""",
                (
                    created_at.astimezone(UTC).isoformat(), int(assets),
                    int(telegram_sent), stored_json_dumps(payload, default=str),
                ),
            )

    def prepare_no_signal_report(
        self, now: datetime, *, interval_hours: float = 4.0,
    ) -> dict[str, object] | None:
        """Return an aggregate only after a complete signal-free window.

        A successfully delivered BUY/SELL starts a fresh window immediately.
        Report delivery is acknowledged separately so a failed Telegram call
        cannot silently consume the report.
        """
        now = now.astimezone(UTC)
        interval = timedelta(hours=max(0.25, float(interval_hours)))
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            state = connection.execute(
                """SELECT window_started_at FROM no_signal_report_state
                WHERE report_type='FOUR_HOUR'"""
            ).fetchone()
            if state is None:
                first = connection.execute(
                    "SELECT MIN(created_at) FROM no_signal_scan_diagnostics"
                ).fetchone()[0]
                if first is None:
                    return None
                window_started = _parse_utc_datetime(first)
                connection.execute(
                    """INSERT INTO no_signal_report_state
                    (report_type,window_started_at,last_sent_at)
                    VALUES('FOUR_HOUR',?,NULL)""",
                    (window_started.isoformat(),),
                )
            else:
                window_started = _parse_utc_datetime(state[0])

            # Report the actual trailing interval, even if an old state row
            # survived a failed delivery/restart.  Without this cap a banner
            # labelled "4 hours" could silently aggregate a day or more.
            report_started = max(window_started, now - interval)
            rows = connection.execute(
                """SELECT created_at,assets,telegram_sent,payload
                FROM no_signal_scan_diagnostics
                WHERE created_at>=? AND created_at<=? ORDER BY created_at""",
                (report_started.isoformat(), now.isoformat()),
            ).fetchall()
            if not rows:
                return None
            def delivered_signal(row):
                if int(row[2])>0:
                    return True
                try:
                    payload=stored_json_loads(row[3])
                    pipeline=payload.get("pipeline",{})
                    return int(pipeline.get("paper_telegram_sent",0))>0
                except (TypeError,ValueError,AttributeError):
                    return False
            last_real_signal = next(
                (row for row in reversed(rows) if delivered_signal(row)), None,
            )
            if last_real_signal is not None:
                # The next no-signal period starts after this scan. Moving the
                # boundary to now avoids reporting a partial four-hour window.
                connection.execute(
                    """UPDATE no_signal_report_state SET window_started_at=?
                    WHERE report_type='FOUR_HOUR'""",
                    (now.isoformat(),),
                )
                return None
            if now - window_started < interval:
                return None

            payloads: list[dict[str, object]] = []
            for row in rows:
                try:
                    decoded = stored_json_loads(row[3])
                except (TypeError, ValueError, json.JSONDecodeError):
                    decoded = {}
                payloads.append(decoded if isinstance(decoded, dict) else {})
            return _aggregate_no_signal_payloads(
                payloads, window_started=report_started, window_ended=now,
                scan_count=len(rows), assets=int(rows[-1][1]),
            )

    def mark_no_signal_report_sent(self, sent_at: datetime) -> None:
        sent_at = sent_at.astimezone(UTC)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO no_signal_report_state
                (report_type,window_started_at,last_sent_at)
                VALUES('FOUR_HOUR',?,?)
                ON CONFLICT(report_type) DO UPDATE SET
                window_started_at=excluded.window_started_at,
                last_sent_at=excluded.last_sent_at""",
                (sent_at.isoformat(), sent_at.isoformat()),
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

    def upsert_chase_pullback_watch(
        self, *, symbol: str, direction: str, confidence: int,
        reference_price: float, trigger_price: float, setup_atr: float,
        now: datetime, ttl_minutes: int = 180,
    ) -> None:
        """Persist a strong CHASE setup until a closed-M5 pullback is reached."""
        expires_at = now + timedelta(minutes=max(15, ttl_minutes))
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO chase_pullback_watches
                (symbol,direction,created_at,updated_at,expires_at,confidence,
                reference_price,trigger_price,setup_atr,status,last_candle_at,last_price)
                VALUES(?,?,?,?,?,?,?,?,?,'WATCHING',NULL,?)
                ON CONFLICT(symbol,direction) DO UPDATE SET
                updated_at=excluded.updated_at,expires_at=excluded.expires_at,
                confidence=MAX(chase_pullback_watches.confidence,excluded.confidence),
                reference_price=CASE WHEN chase_pullback_watches.status='WATCHING'
                    THEN chase_pullback_watches.reference_price ELSE excluded.reference_price END,
                trigger_price=CASE WHEN chase_pullback_watches.status='WATCHING'
                    THEN chase_pullback_watches.trigger_price ELSE excluded.trigger_price END,
                setup_atr=CASE WHEN chase_pullback_watches.status='WATCHING'
                    THEN chase_pullback_watches.setup_atr ELSE excluded.setup_atr END,
                status=CASE WHEN chase_pullback_watches.status='TRIGGERED'
                    THEN 'TRIGGERED' ELSE 'WATCHING' END,
                last_price=excluded.last_price""",
                (symbol, direction, now.isoformat(), now.isoformat(), expires_at.isoformat(),
                 int(confidence), float(reference_price), float(trigger_price),
                 float(setup_atr), float(reference_price)),
            )

    def observe_chase_pullback_watches(
        self, symbol: str, *, candle_at: datetime, high: float, low: float,
        close: float, now: datetime,
    ) -> tuple[dict[str, object], ...]:
        """Return a watch once when the configured pullback was actually touched."""
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                "UPDATE chase_pullback_watches SET status='EXPIRED',updated_at=? "
                "WHERE status='WATCHING' AND expires_at<?",
                (now.isoformat(), now.isoformat()),
            )
            rows = connection.execute(
                """SELECT direction,trigger_price,last_candle_at,confidence,reference_price,setup_atr
                FROM chase_pullback_watches WHERE symbol=? AND status='WATCHING' AND expires_at>=?""",
                (symbol, now.isoformat()),
            ).fetchall()
            ready = []
            for direction, trigger, last_candle_at, confidence, reference, setup_atr in rows:
                if last_candle_at == candle_at.isoformat():
                    continue
                touched = low <= trigger if direction == 'BUY' else high >= trigger
                connection.execute(
                    "UPDATE chase_pullback_watches SET last_candle_at=?,last_price=?,updated_at=? "
                    "WHERE symbol=? AND direction=?",
                    (candle_at.isoformat(), close, now.isoformat(), symbol, direction),
                )
                if not touched:
                    continue
                connection.execute(
                    "UPDATE chase_pullback_watches SET status='TRIGGERED',updated_at=?,last_price=? "
                    "WHERE symbol=? AND direction=?",
                    (now.isoformat(), close, symbol, direction),
                )
                ready.append({
                    'direction': direction, 'trigger_price': trigger,
                    'confidence': confidence, 'reference_price': reference,
                    'setup_atr': setup_atr,
                })
        return tuple(ready)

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

    def strategy_performance(self, strategy_version: str, *, limit: int = 8) -> dict[str, float | int]:
        """Return resolved 4h outcomes for one explicitly versioned strategy."""
        wanted = max(1, int(limit))
        with closing(sqlite3.connect(self.database_path)) as connection:
            rows = connection.execute(
                """SELECT s.outcome,a.payload
                FROM signal_snapshots s JOIN analyses a ON a.id=s.analysis_id
                WHERE s.horizon='4h' AND s.outcome IN ('WIN','LOSS','BREAKEVEN')
                ORDER BY a.created_at DESC,s.rowid DESC"""
            ).fetchall()
        outcomes: list[str] = []
        for outcome, payload_json in rows:
            try:
                payload = stored_json_loads(payload_json)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            context = payload.get("review_context", {}) if isinstance(payload, dict) else {}
            if not isinstance(context, dict) or context.get("strategy_version") != strategy_version:
                continue
            outcomes.append(str(outcome))
            if len(outcomes) >= wanted:
                break
        wins = sum(value == "WIN" for value in outcomes)
        losses = sum(value == "LOSS" for value in outcomes)
        return {
            "sample_size": len(outcomes), "wins": wins, "losses": losses,
            "win_rate": round(wins / len(outcomes) * 100, 2) if outcomes else 0.0,
        }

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
                """CREATE TABLE IF NOT EXISTS no_signal_scan_diagnostics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,created_at TEXT NOT NULL,
                assets INTEGER NOT NULL,telegram_sent INTEGER NOT NULL,
                payload TEXT NOT NULL)"""
            )
            connection.execute(
                """CREATE INDEX IF NOT EXISTS no_signal_scan_created_at
                ON no_signal_scan_diagnostics(created_at)"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS no_signal_report_state (
                report_type TEXT PRIMARY KEY,window_started_at TEXT NOT NULL,
                last_sent_at TEXT)"""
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
                """CREATE TABLE IF NOT EXISTS chase_pullback_watches (
                symbol TEXT NOT NULL,direction TEXT NOT NULL,created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,expires_at TEXT NOT NULL,confidence INTEGER NOT NULL,
                reference_price REAL NOT NULL,trigger_price REAL NOT NULL,setup_atr REAL NOT NULL,
                status TEXT NOT NULL,last_candle_at TEXT,last_price REAL,
                PRIMARY KEY(symbol,direction))"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS chase_pullback_watches_status_expires "
                "ON chase_pullback_watches(status,expires_at)"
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


def _parse_utc_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _sum_numeric_maps(
    payloads: list[dict[str, object]], field: str,
) -> dict[str, int]:
    result: dict[str, int] = {}
    for payload in payloads:
        values = payload.get(field)
        if not isinstance(values, dict):
            continue
        for name, value in values.items():
            try:
                result[str(name)] = result.get(str(name), 0) + int(value)
            except (TypeError, ValueError):
                continue
    return result


def _aggregate_no_signal_payloads(
    payloads: list[dict[str, object]], *, window_started: datetime,
    window_ended: datetime, scan_count: int, assets: int,
) -> dict[str, object]:
    priorities: dict[str, object] = {}
    unavailable: dict[str, object] = {}
    near_misses: list[object] = []
    ai_reviews: dict[tuple[str, ...], dict[str, object]] = {}
    for payload in payloads:
        current_priorities = payload.get("priority_symbols")
        if isinstance(current_priorities, dict):
            priorities.update(current_priorities)
        current_unavailable = payload.get("unavailable")
        if isinstance(current_unavailable, dict):
            unavailable.update(current_unavailable)
        current_near_misses = payload.get("near_misses")
        if isinstance(current_near_misses, list) and current_near_misses:
            near_misses = current_near_misses
        current_ai_reviews = payload.get("ai_reviews")
        if isinstance(current_ai_reviews, list):
            for raw in current_ai_reviews:
                if not isinstance(raw, dict):
                    continue
                key = tuple(str(raw.get(name, "")) for name in (
                    "symbol", "direction", "web_status", "web_bias",
                    "ai_verdict", "final_blocker", "ai_reason",
                ))
                existing = ai_reviews.get(key)
                occurrences = int(existing.get("occurrences", 0)) + 1 if existing else 1
                ai_reviews[key] = {**raw, "occurrences": occurrences}
    return {
        "window_started_at": window_started.isoformat(),
        "window_ended_at": window_ended.isoformat(),
        "scan_count": int(scan_count), "assets": int(assets),
        "instrument_evaluations": int(scan_count) * int(assets),
        "blockers": _sum_numeric_maps(payloads, "blockers"),
        "funnel": _sum_numeric_maps(payloads, "funnel"),
        "pipeline": _sum_numeric_maps(payloads, "pipeline"),
        "decisions": _sum_numeric_maps(payloads, "decisions"),
        "priority_symbols": priorities,
        "unavailable": unavailable,
        "near_misses": near_misses,
        "ai_reviews": list(ai_reviews.values())[-8:],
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


def _ai_setup_change_signature(context: object) -> str:
    """Stable subset that changes when a new structural setup appears."""
    if not isinstance(context, dict):
        return ""
    payload = {
        "trend_path": context.get("trend_path"),
        "confirmation_tier": context.get("confirmation_tier"),
        "market_structure": context.get("market_structure"),
        "price_action": context.get("price_action"),
        "decision_soft_penalties": context.get("decision_soft_penalties"),
        "confirmed_setup_watches": context.get("confirmed_setup_watches"),
    }
    try:
        return json.dumps(payload, sort_keys=True, default=str, ensure_ascii=False)
    except Exception:
        return str(payload)
