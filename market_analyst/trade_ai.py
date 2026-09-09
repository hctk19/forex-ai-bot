"""Final OpenAI review for deterministic A/A+ trade candidates."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Mapping

from .models import (
    MarketAnalysis, SetupQuality, TradeAIReview, TradeAIVerdict, TradeWebBias,
    TradeWebResearch, TradeWebResearchStatus, TradeWebSourceItem, TradeWebStance,
)
from .openai_usage import TokenUsageAccumulator
from .openai_gateway import OpenAIBudgetBlocked, OpenAIGateway, OpenAIStage


LOG = logging.getLogger("market_analyst.trade_ai")


@dataclass(frozen=True)
class TradeReviewResult:
    review: TradeAIReview
    cache_hit: bool
    api_called: bool


class OpenAITradeReviewer:
    """Reviews an existing trade only; it cannot create or alter a trade."""

    def __init__(
        self,
        database_path: str | Path,
        *,
        api_key: str | None = None,
        model: str | None = None,
        client=None,
        gateway: OpenAIGateway | None = None,
    ) -> None:
        self.database_path = str(database_path)
        self.api_key = api_key if api_key is not None else os.getenv("OPENAI_API_KEY", "").strip()
        self.model = model or os.getenv("OPENAI_TRADE_REVIEW_MODEL", "gpt-5")
        self.enabled = os.getenv("AI_TRADE_REVIEW_ENABLED", "true").lower() == "true"
        self.cache_seconds = max(1, int(os.getenv("AI_TRADE_REVIEW_CACHE_SEC", "1800")))
        self._client_override = client
        self._standalone_gateway = gateway is None
        self.gateway = gateway or OpenAIGateway(self.database_path)
        self._metrics = {
            "candidates": 0, "cache_hits": 0, "openai_calls": 0,
            "approved": 0, "rejected": 0, "no_opinion": 0, "unavailable": 0,
        }
        self._usage = TokenUsageAccumulator()
        self._initialize()

    def review_candidate(self, analysis: MarketAnalysis) -> TradeReviewResult:
        if analysis.decision.value not in {"BUY", "SELL"}:
            raise ValueError("Final trade review accepts BUY/SELL candidates only.")
        if analysis.setup_quality not in {SetupQuality.A, SetupQuality.A_PLUS}:
            raise ValueError("Final trade review accepts A/A+ candidates only.")
        if self._standalone_gateway:
            self.gateway.begin_scan("standalone", f"trade-{analysis.asset}-{analysis.created_at.isoformat()}")
        self._metrics["candidates"] += 1
        snapshot = trade_review_snapshot(analysis)
        fingerprint = _fingerprint(snapshot)
        cached = self._read_cache(fingerprint)
        if cached is not None:
            self._metrics["cache_hits"] += 1
            self._count(cached)
            return TradeReviewResult(cached, True, False)
        if not self.enabled:
            review = self._unavailable("AI son kontrolü devre dışı; zorunlu değil.")
            self._count(review)
            return TradeReviewResult(review, False, False)
        if not self.api_key:
            review = self._unavailable("OpenAI anahtarı bulunmadığı için AI son kontrolü yapılamadı.")
            self._count(review)
            return TradeReviewResult(review, False, False)

        response = None
        before = self.gateway.stage_calls(OpenAIStage.TRADE_AI)
        try:
            client = self._client_override or self._create_client()
            response = self.gateway.responses_create(
                stage=OpenAIStage.TRADE_AI, model=self.model,
                operation="final_trade_review", client=client,
                request_kwargs={
                    "model": self.model,
                    "max_output_tokens": max(700, int(os.getenv(
                        "OPENAI_TRADE_MAX_OUTPUT_TOKENS_PER_CALL", "2500",
                    ))),
                    "input": build_trade_review_prompt(snapshot),
                    "store": False,
                    "text": {"format": {
                        "type": "json_schema", "name": "trade_ai_review",
                        "strict": True, "schema": trade_review_schema(),
                    }},
                },
            )
            self._metrics["openai_calls"] += 1
            self._usage.record(response)
            payload = json.loads(response.output_text)
            review = _review_from_payload(payload, self.model, analysis.web_research)
            review = calibrate_trade_review(analysis, review)
            self._write_cache(fingerprint, review)
        except Exception as exc:
            api_called = self.gateway.stage_calls(OpenAIStage.TRADE_AI) > before
            if response is None and api_called:
                self._metrics["openai_calls"] += 1
                self._usage.record(None)
            if not isinstance(exc, OpenAIBudgetBlocked):
                LOG.warning(
                    "AI_TRADE_REVIEW_ERROR | error_type=%s | model=%s",
                    type(exc).__name__, self.model,
                )
            review = self._unavailable("OpenAI servisine ulaşılamadığı için AI son kontrolü tamamlanamadı.")
        self._count(review)
        return TradeReviewResult(
            review, False,
            self.gateway.stage_calls(OpenAIStage.TRADE_AI) > before,
        )

    def metrics(self) -> Mapping[str, int]:
        metrics = dict(self._metrics)
        usage = self._usage.totals(api_calls=metrics["openai_calls"])
        metrics.update({
            "input_tokens": usage.input_tokens,
            "cached_input_tokens": usage.cached_input_tokens,
            "output_tokens": usage.output_tokens,
        })
        return metrics

    def _create_client(self):
        from openai import OpenAI
        return OpenAI(api_key=self.api_key)

    def _unavailable(self, summary: str) -> TradeAIReview:
        return TradeAIReview(
            verdict=TradeAIVerdict.NO_OPINION,
            confidence=0,
            summary=summary,
            decision_reason=summary,
            technical_assessment="Teknik değerlendirme yapılamadı.",
            structure_assessment="Yapı değerlendirmesi yapılamadı.",
            level_assessment="Entry/SL/TP seviyeleri AI tarafından incelenemedi.",
            news_macro_assessment="Haber ve makro değerlendirmesi yapılamadı.",
            risk_assessment="Risk değerlendirmesi yapılamadı.",
            warnings=(summary,),
            levels_plausible=False,
            risk_acceptable=False,
            model=self.model,
            reviewed_at=datetime.now(UTC),
            available=False,
            timing="AVOID",
            evidence_balance="INSUFFICIENT",
            data_quality_acceptable=False,
            event_risk_acceptable=False,
            correlation_consistent=False,
            session_execution_acceptable=False,
            holistic_assessment=summary,
        )

    def _count(self, review: TradeAIReview) -> None:
        if not review.available:
            self._metrics["unavailable"] += 1
        elif review.verdict == TradeAIVerdict.APPROVE:
            self._metrics["approved"] += 1
        elif review.verdict == TradeAIVerdict.REJECT:
            self._metrics["rejected"] += 1
        else:
            self._metrics["no_opinion"] += 1

    def _initialize(self) -> None:
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS trade_ai_cache (
                fingerprint TEXT PRIMARY KEY,created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,payload TEXT NOT NULL)"""
            )

    def _read_cache(self, fingerprint: str) -> TradeAIReview | None:
        now = datetime.now(UTC)
        with closing(sqlite3.connect(self.database_path)) as connection:
            row = connection.execute(
                "SELECT expires_at,payload FROM trade_ai_cache WHERE fingerprint=?",
                (fingerprint,),
            ).fetchone()
        if not row or datetime.fromisoformat(row[0]) <= now:
            return None
        try:
            payload = json.loads(row[1])
            return TradeAIReview(
                verdict=TradeAIVerdict(payload["verdict"]),
                confidence=int(payload["confidence"]),
                summary=payload["summary"], decision_reason=payload["decision_reason"],
                technical_assessment=payload["technical_assessment"],
                structure_assessment=payload["structure_assessment"],
                level_assessment=payload["level_assessment"],
                news_macro_assessment=payload["news_macro_assessment"],
                risk_assessment=payload["risk_assessment"],
                warnings=tuple(payload["warnings"]),
                levels_plausible=bool(payload["levels_plausible"]),
                risk_acceptable=bool(payload["risk_acceptable"]),
                model=payload["model"],
                reviewed_at=datetime.fromisoformat(payload["reviewed_at"]),
                available=bool(payload.get("available", True)),
                web_research=_web_research_from_payload(payload.get("web_research")),
                timing=str(payload.get("timing", "ENTER_NOW")),
                evidence_balance=str(payload.get("evidence_balance", "SUPPORTS")),
                data_quality_acceptable=bool(payload.get("data_quality_acceptable", True)),
                event_risk_acceptable=bool(payload.get("event_risk_acceptable", True)),
                correlation_consistent=bool(payload.get("correlation_consistent", True)),
                session_execution_acceptable=bool(payload.get("session_execution_acceptable", True)),
                holistic_assessment=str(payload.get("holistic_assessment", "")),
                entry_instruction=str(payload.get("entry_instruction", "")),
                hold_instruction=str(payload.get("hold_instruction", "")),
                exit_instruction=str(payload.get("exit_instruction", "")),
                invalidation_instruction=str(payload.get("invalidation_instruction", "")),
                rr_assessment=str(payload.get("rr_assessment", "")),
            )
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return None

    def _write_cache(self, fingerprint: str, review: TradeAIReview) -> None:
        now = datetime.now(UTC)
        payload = json.dumps(asdict(review), default=_json_default, ensure_ascii=False)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO trade_ai_cache(fingerprint,created_at,expires_at,payload)
                VALUES(?,?,?,?) ON CONFLICT(fingerprint) DO UPDATE SET
                created_at=excluded.created_at,expires_at=excluded.expires_at,payload=excluded.payload""",
                (
                    fingerprint, now.isoformat(),
                    (now + timedelta(seconds=self.cache_seconds)).isoformat(), payload,
                ),
            )


def trade_review_schema() -> dict[str, object]:
    fields = {
        "verdict": {"type": "string", "enum": [item.value for item in TradeAIVerdict]},
        "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
        "summary": {"type": "string"},
        "decision_reason": {"type": "string"},
        "technical_assessment": {"type": "string"},
        "structure_assessment": {"type": "string"},
        "level_assessment": {"type": "string"},
        "news_macro_assessment": {"type": "string"},
        "risk_assessment": {"type": "string"},
        "warnings": {"type": "array", "items": {"type": "string"}},
        "levels_plausible": {"type": "boolean"},
        "risk_acceptable": {"type": "boolean"},
        "timing": {
            "type": "string", "enum": ["ENTER_NOW", "WAIT_RETEST", "AVOID"],
        },
        "evidence_balance": {
            "type": "string",
            "enum": ["SUPPORTS", "MIXED", "CONTRADICTS", "INSUFFICIENT"],
        },
        "data_quality_acceptable": {"type": "boolean"},
        "event_risk_acceptable": {"type": "boolean"},
        "correlation_consistent": {"type": "boolean"},
        "session_execution_acceptable": {"type": "boolean"},
        "holistic_assessment": {"type": "string"},
        "entry_instruction": {"type": "string"},
        "hold_instruction": {"type": "string"},
        "exit_instruction": {"type": "string"},
        "invalidation_instruction": {"type": "string"},
        "rr_assessment": {"type": "string"},
    }
    return {
        "type": "object", "additionalProperties": False,
        "required": list(fields), "properties": fields,
    }


def trade_review_snapshot(analysis: MarketAnalysis) -> dict[str, object]:
    idea = analysis.trade_idea
    validation = analysis.trade_plan_validation
    if idea is None or validation is None or not validation.is_valid:
        raise ValueError("AI review requires a validated deterministic trade plan.")
    context = analysis.review_context if isinstance(analysis.review_context, Mapping) else {}
    compact_context = {
        key: context.get(key)
        for key in (
            "asset_class", "reference_price", "reference_price_source",
            "setup_atr_timeframe", "timeframe_trends", "technical_evidence",
            "market_structure", "price_action", "volatility",
            "news_macro_narrative", "economic_calendar_events",
            "macro_observations", "correlation_evidence", "session",
            "closed_candle_timeframes",
            "signal_safety", "data_integrity",
        )
        if key in context
    }
    compact_context["economic_calendar_events"] = list(compact_context.get("economic_calendar_events") or ())[:4]
    compact_context["macro_observations"] = list(compact_context.get("macro_observations") or ())[:4]
    compact_context["news_macro_narrative"] = _bounded(compact_context.get("news_macro_narrative"), 600)
    validation_rr = 0.0
    try:
        validation_rr = float(validation.tp_rr_values[0]) if validation.tp_rr_values else 0.0
    except (TypeError, ValueError, IndexError):
        validation_rr = 0.0
    strong_confirmation_lane = bool(
        analysis.setup_quality in {SetupQuality.A, SetupQuality.A_PLUS}
        and str(context.get("confirmation_tier", "")) == "STRONG_CONFIRMATION"
        and str(context.get("trend_path", "")) in {"STRICT", "PULLBACK_CONTINUATION"}
        and context.get("price_action_contradiction") is not True
        and validation_rr + 1e-9 >= float(validation.minimum_rr)
    )
    return {
        "symbol": analysis.asset,
        "candidate_created_at": analysis.created_at.isoformat(),
        "decision": analysis.decision.value,
        "quality": analysis.setup_quality.value,
        "deterministic_confidence": analysis.confidence,
        "regime": analysis.regime.value,
        "reference_price": validation.reference_price,
        "reference_price_source": validation.reference_price_source,
        "entry_low": idea.entry_low,
        "entry_high": idea.entry_high,
        "sl": idea.invalidation,
        "targets": [asdict(item) for item in idea.target_details[:3]],
        "trade_plan_validation": {
            "is_valid": validation.is_valid,
            "reference_price": validation.reference_price,
            "reference_price_source": validation.reference_price_source,
            "setup_atr": validation.setup_atr,
            "stop_distance": validation.stop_distance,
            "stop_atr_multiple": validation.stop_atr_multiple,
            "stop_percent": validation.stop_percent,
            "minimum_rr": validation.minimum_rr,
            "tp_rr_values": list(validation.tp_rr_values),
            "problems": list(validation.problems)[:4],
            "notes": list(validation.notes)[:4],
        },
        "evidence": compact_context,
        "reasons_for": [asdict(item) for item in analysis.reasons_for[:4]],
        "reasons_against": [asdict(item) for item in analysis.reasons_against[:4]],
        "data_quality_notes": [_bounded(item, 240) for item in analysis.data_quality_notes[:4]],
        "web_research": asdict(analysis.web_research) if analysis.web_research else None,
        "review_scope": "MACRO_EXECUTION_ONLY" if strong_confirmation_lane else "HOLISTIC_LAST_MILE",
        "execution_contract": {
            "live_bid_ask_and_spread_checked_after_ai": True,
            "missing_pre_review_bid_ask_is_not_a_rejection_reason": True,
            "final_live_rr_and_spread_gate_cannot_be_bypassed": True,
        },
        "evidence_version": "holistic-trade-review-v3-compact",
    }


def build_trade_review_prompt(snapshot: Mapping[str, object]) -> str:
    return (
        "Respond in Turkish. Never invent news, prices, indicators or events. "
        "Do not invent or infer unnamed support/resistance levels. "
        "Türkçe yanıt ver ve kısa, profesyonel işlem dili kullan. Sen deterministik filtrelerden "
        "geçmiş A/A+ bir scalp/intraday adayının SON işlem değerlendiricisisin. Görevin kusursuz "
        "setup aramak değildir; verilen adayın şu anda işlem yapılabilir yeterli bir edge taşıyıp "
        "taşımadığını ayırmaktır. Deterministik hard güvenlik kapılarını yeniden icat etme veya "
        "normal piyasa kusurlarını ikinci kez hard veto yapma. Yalnızca sağlanan kanıtı kullan; "
        "haber, fiyat, gösterge, destek/direnç veya olay uydurma. Entry, SL ve TP seviyelerini "
        "değiştirme veya yeni fiyat seviyesi uydurma; yön oluşturma ya da tersine çevirme. Verilen "
        "entry/SL/TP seviyelerini bir trader gibi yorumla: ne zaman girileceğini, hangi mevcut hedefe "
        "kadar tutulacağını, ne zaman beklenmesi veya çıkılması gerektiğini açıkça anlat.\n\n"
        "Eğer candidate JSON içindeki review_scope=MACRO_EXECUTION_ONLY ise deterministik teknik kararlar "
        "(trend, yapı, stop, target, minimum RR ve price-action pass) zaten kabul edilmiştir. Bu durumda "
        "teknik göstergeleri yeniden veto üretmek için kullanma; yalnız veri/tazelik, gerçek event-haber-makro, "
        "korelasyon, seans/likidite ve yürütme riski materyal veto oluşturabilir. technical_assessment, "
        "structure_assessment ve level_assessment alanlarını verilen deterministik sonucu özetlemek için doldur.\n\n"
        "Karar sözleşmesi üç durumdur: "
        "(A) APPROVE + timing=ENTER_NOW = APPROVE_NOW; "
        "(B) NO_OPINION + timing=WAIT_RETEST = geçici WAIT_RETEST; "
        "(C) REJECT + timing=AVOID = gerçek veto. REJECT'i yalnız materyal veto olduğunda kullan. "
        "WAIT_RETEST ile REJECT'i birbirine karıştırma.\n\n"
        "Bu inceleme canlı broker yürütme kontrolünden ÖNCE yapılır. Bu aşamada bid/ask veya "
        "spread bulunmaması tek başına REJECT, NO_OPINION, AVOID ya da "
        "session_execution_acceptable=false nedeni değildir. Gerçek bid/ask, spread, fiyat yaşı, "
        "giriş bandı ve final RR hemen sonra zorunlu deterministik IG kapısında kontrol edilir. "
        "Elindeki kapanmış mum verisi gerçekten bayatsa veya seans/piyasa uygun değilse bunu veto et; "
        "yalnız gelecekteki broker kontrolünün henüz yapılmamış olmasını veri hatası sayma.\n\n"
        "Gerçek REJECT/AVOID veto örnekleri: işlem yönüne açık ve materyal M15/H1/H4 yapı çatışması; "
        "geçersiz veya mantıksız Entry-SL-TP; minimum RR'nin fiilen sağlanmaması; ciddi veri/tazelik "
        "sorunu; doğrudan ilgili yüksek etkili yaklaşan olay riski; güçlü ve güncel web/makro "
        "contradiction; belirgin korelasyon çatışması; piyasa/seans yürütmesinin gerçekten uygunsuz "
        "olması; setup'ın zaten invalid olması. Bunlardan biri varsa structured boolean alanında da "
        "ilgili kabul edilebilirlik değerini false yap ve REJECT+AVOID ver.\n\n"
        "Tek başına hard veto OLMAYAN olağan kusurlar: M5'in nötr olması; H1/H4 yönle uyumluyken "
        "daha yüksek bağlamın nötr olması; doğrudan karşıt olmayan MIXED/NEUTRAL web haberi; minimum "
        "RR sağlanıyorsa RR'nin 1.20-1.30 gibi mütevazı olması; normal bir momentum uyarısı; soft "
        "CHASE_BOLLINGER uyarısı; safety bridge tarafından soft flag'e çevrilmiş opposing-zone yakınlığı; "
        "mikro direnç/destek yakınlığı. Bunları toplam kanıtla tart, fakat tek başına REJECT nedeni yapma.\n\n"
        "Özellikle quality=A+ + STRONG_CONFIRMATION + trend_path=STRICT + opposing_weight=0 + "
        "geçerli RR + geçerli stop/target + ciddi event/web contradiction yok kombinasyonunda varsayılan "
        "soru 'mükemmel mi?' değil 'şimdi işlem için yeterli edge var mı?' olmalıdır. Materyal veto "
        "yoksa ve timing gerçekten uygunsa APPROVE_NOW vermekten kaçınma. A quality setup'ta da aynı "
        "mantığı uygula fakat daha ihtiyatlı ol.\n\n"
        "WAIT_RETEST yalnız mevcut kanıtta adı geçen gerçek bir retest/entry şartı varsa kullanılmalı. "
        "Belirsiz 'biraz daha teyit bekle' ifadesi WAIT_RETEST için yeterli değildir. Eğer WAIT_RETEST "
        "seçersen hangi mevcut seviye/bölge/kapalı mum koşulunun beklendiğini entry_instruction içinde "
        "açıkça yaz; yeni fiyat seviyesi UYDURMA. Materyal veto yok ve böyle somut bir bekleme şartı da "
        "yoksa iyi A/A+ adayı gereksiz yere WAIT'e atma.\n\n"
        "Kararı birlikte değerlendir: (1) veri/tazelik/ölçek, (2) M5-M15-H1-H4 giriş zamanlaması ile "
        "D1-W1 bağlamı, (3) piyasa yapısı ve invalidasyon, (4) Bollinger/RSI/MACD/ADX uzaması ve hareketin zaten fiyatlanıp fiyatlanmadığı, "
        "(5) volatilite/likidite/seans, (6) ekonomik takvim + güncel haber/web, (7) korelasyon, "
        "(8) Entry-SL-TP ve gerçek RR. Teknik göstergeler tek başına APPROVE nedeni değildir; aynı "
        "şekilde tek bir zayıf gösterge veya nötr haber de tek başına REJECT nedeni değildir.\n\n"
        "APPROVE için levels_plausible, risk_acceptable, data_quality_acceptable, "
        "event_risk_acceptable, correlation_consistent ve session_execution_acceptable alanlarının "
        "tamamı true olmalı. evidence_balance SUPPORTS olabilir; MIXED ise yalnız karşıt kanıt materyal "
        "değilse ve toplam edge belirginse APPROVE düşünülebilir. CONTRADICTS/INSUFFICIENT ise APPROVE "
        "verme. holistic_assessment alanında teknik, makro-haber, korelasyon, zamanlama ve riski tek "
        "sonuçta birleştir. hold_instruction alanında yalnız verilen TP'lerden hangisine kadar "
        "taşınacağını, exit_instruction alanında erken çıkış mantığını, invalidation_instruction "
        "alanında mevcut SL/yapısal invalidasyonu, rr_assessment alanında mevcut RR'yi açıkla.\n\n"
        "Deterministic trade candidate JSON:\n"
        + json.dumps(snapshot, default=_json_default, ensure_ascii=False, sort_keys=True)
    )


def _safe_int(value: object, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def calibrate_trade_review(analysis: MarketAnalysis, review: TradeAIReview) -> TradeAIReview:
    """Reconcile internally inconsistent AI verdicts without bypassing real vetoes.

    The deterministic pipeline already owns hard safety. This layer never turns a
    true data/event/session/level/risk/web contradiction into a trade. It only
    prevents a text-level preference for perfection from masquerading as REJECT.
    """
    if not review.available:
        return review

    context = analysis.review_context if isinstance(analysis.review_context, Mapping) else {}
    validation = analysis.trade_plan_validation
    try:
        actual_rr = float(validation.tp_rr_values[0]) if validation and validation.tp_rr_values else 0.0
        minimum_rr = float(validation.minimum_rr) if validation else 999.0
    except (TypeError, ValueError, IndexError):
        actual_rr, minimum_rr = 0.0, 999.0

    web = review.web_research
    try:
        web_floor = int(os.getenv("AI_WEB_CONTRADICTION_MIN_CONFIDENCE", "60"))
    except ValueError:
        web_floor = 60
    strong_web_veto = bool(
        web is not None
        and web.overall_web_bias == TradeWebBias.CONTRADICTS
        and int(getattr(web, "confidence", 0) or 0) >= max(0, min(100, web_floor))
    )
    balance = str(getattr(review, "evidence_balance", "INSUFFICIENT")).upper()
    timing = str(getattr(review, "timing", "AVOID")).upper()
    material_veto = any((
        not bool(review.levels_plausible),
        not bool(review.risk_acceptable),
        not bool(getattr(review, "data_quality_acceptable", True)),
        not bool(getattr(review, "event_risk_acceptable", True)),
        not bool(getattr(review, "correlation_consistent", True)),
        not bool(getattr(review, "session_execution_acceptable", True)),
        balance in {"CONTRADICTS", "INSUFFICIENT"},
        strong_web_veto,
        actual_rr + 1e-9 < minimum_rr,
    ))

    # A real veto is sacred. Normalize its timing so downstream semantics stay clear.
    if review.verdict == TradeAIVerdict.REJECT and material_veto:
        if timing != "AVOID":
            return replace(review, timing="AVOID")
        return review

    # REJECT + WAIT_RETEST without a material veto is not a permanent rejection.
    # Reclassify it as a temporary wait, which also prevents rejection-dedup from
    # treating a potentially valid retest setup as dead for the whole window.
    if review.verdict == TradeAIVerdict.REJECT and not material_veto and timing == "WAIT_RETEST":
        LOG.info(
            "AI_DECISION_RECONCILED | symbol=%s | from=REJECT | to=NO_OPINION | "
            "timing=WAIT_RETEST | reason=NO_MATERIAL_VETO",
            analysis.asset,
        )
        return replace(
            review, verdict=TradeAIVerdict.NO_OPINION,
            summary=f"WAIT_RETEST: {review.summary}",
            decision_reason=f"WAIT_RETEST_NO_MATERIAL_VETO: {review.decision_reason}",
        )

    strong_setup = bool(
        analysis.setup_quality in {SetupQuality.A, SetupQuality.A_PLUS}
        and str(context.get("confirmation_tier", "")) == "STRONG_CONFIRMATION"
        and str(context.get("trend_path", "")) in {"STRICT", "PULLBACK_CONTINUATION"}
        and context.get("price_action_contradiction") is not True
        and str(context.get("regime_gate_actual", "")) not in {"manipulation", "unknown", "news_driven"}
        and actual_rr + 1e-9 >= minimum_rr
    )
    try:
        reconcile_conf = int(os.getenv("AI_A_PLUS_RECONCILE_MIN_CONFIDENCE", "72"))
    except ValueError:
        reconcile_conf = 72
    reconcile_conf = max(60, min(95, reconcile_conf))

    # In the strong-confirmation lane, deterministic technical safety already passed.
    # A model-side technical preference cannot become a second hard gate. Real
    # macro/event/data/session/correlation/level/risk vetoes remain sacred.
    if (
        review.verdict == TradeAIVerdict.REJECT
        and strong_setup
        and not material_veto
        and timing == "ENTER_NOW"
        and balance in {"SUPPORTS", "MIXED"}
    ):
        LOG.warning(
            "AI_STRONG_CONFIRMATION_TECHNICAL_VETO_SUPPRESSED | symbol=%s | "
            "quality=%s | confidence=%s | rr=%.2f",
            analysis.asset, analysis.setup_quality.value, review.confidence, actual_rr,
        )
        return replace(
            review, verdict=TradeAIVerdict.APPROVE, timing="ENTER_NOW",
            summary=f"APPROVE_NOW_STRONG_CONFIRMATION: {review.summary}",
            decision_reason=f"MACRO_EXECUTION_ONLY_RECONCILIATION: {review.decision_reason}",
        )

    # Only repair an internally contradictory verdict: the model says ENTER_NOW,
    # all structured safety fields are acceptable, evidence is SUPPORTS/MIXED, yet
    # labels the same setup REJECT. This is not an override of genuine caution.
    if (
        review.verdict == TradeAIVerdict.REJECT
        and strong_setup
        and not material_veto
        and timing == "ENTER_NOW"
        and balance in {"SUPPORTS", "MIXED"}
        and int(review.confidence) >= reconcile_conf
    ):
        LOG.warning(
            "AI_DECISION_RECONCILED | symbol=%s | from=REJECT | to=APPROVE | "
            "quality=A+ | confidence=%s | rr=%.2f | reason=STRUCTURED_FIELDS_SUPPORT_ENTRY",
            analysis.asset, review.confidence, actual_rr,
        )
        return replace(
            review, verdict=TradeAIVerdict.APPROVE, timing="ENTER_NOW",
            summary=f"APPROVE_NOW: {review.summary}",
            decision_reason=f"STRUCTURED_APPROVAL_RECONCILIATION: {review.decision_reason}",
        )

    return review


def _fingerprint(snapshot: Mapping[str, object]) -> str:
    payload = json.dumps(
        _semantic_cache_value(snapshot), default=_json_default,
        ensure_ascii=False, sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _semantic_cache_value(value: object, *, key: str = "") -> object:
    """Stabilize the same setup across adjacent scans without hiding changes."""
    if isinstance(value, Mapping):
        return {
            str(item_key): _semantic_cache_value(item_value, key=str(item_key))
            for item_key, item_value in value.items()
            if str(item_key) not in {"candidate_created_at", "researched_at"}
        }
    if isinstance(value, (list, tuple)):
        return [_semantic_cache_value(item, key=key) for item in value]
    if isinstance(value, float):
        return float(f"{value:.5g}")
    return value


def _bounded(value: object, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


def _review_from_payload(
    payload: Mapping[str, object], model: str,
    web_research: TradeWebResearch | None = None,
) -> TradeAIReview:
    return TradeAIReview(
        verdict=TradeAIVerdict(str(payload["verdict"])),
        confidence=int(payload["confidence"]),
        summary=str(payload["summary"]),
        decision_reason=str(payload["decision_reason"]),
        technical_assessment=str(payload["technical_assessment"]),
        structure_assessment=str(payload["structure_assessment"]),
        level_assessment=str(payload["level_assessment"]),
        news_macro_assessment=str(payload["news_macro_assessment"]),
        risk_assessment=str(payload["risk_assessment"]),
        warnings=tuple(str(item) for item in payload["warnings"]),
        levels_plausible=bool(payload["levels_plausible"]),
        risk_acceptable=bool(payload["risk_acceptable"]),
        model=model, reviewed_at=datetime.now(UTC), available=True,
        web_research=web_research,
        timing=str(payload.get("timing", "ENTER_NOW")),
        evidence_balance=str(payload.get("evidence_balance", "SUPPORTS")),
        data_quality_acceptable=bool(payload.get("data_quality_acceptable", True)),
        event_risk_acceptable=bool(payload.get("event_risk_acceptable", True)),
        correlation_consistent=bool(payload.get("correlation_consistent", True)),
        session_execution_acceptable=bool(payload.get("session_execution_acceptable", True)),
        holistic_assessment=str(payload.get("holistic_assessment", payload.get("summary", ""))),
        entry_instruction=str(payload.get("entry_instruction", "")),
        hold_instruction=str(payload.get("hold_instruction", "")),
        exit_instruction=str(payload.get("exit_instruction", "")),
        invalidation_instruction=str(payload.get("invalidation_instruction", "")),
        rr_assessment=str(payload.get("rr_assessment", "")),
    )


def _web_research_from_payload(payload: object) -> TradeWebResearch | None:
    if not isinstance(payload, Mapping):
        return None
    try:
        sources = tuple(TradeWebSourceItem(
            str(item["title"]), str(item["publisher"]), str(item["url"]),
            datetime.fromisoformat(str(item["published_at"])) if item.get("published_at") else None,
            str(item["relevance"]), TradeWebStance(str(item["stance"])),
        ) for item in payload["source_items"])
        return TradeWebResearch(
            TradeWebResearchStatus(str(payload["status"])), str(payload["summary"]),
            tuple(str(item) for item in payload["supports_trade"]),
            tuple(str(item) for item in payload["contradicts_trade"]),
            tuple(str(item) for item in payload["critical_risks"]),
            tuple(str(item) for item in payload["upcoming_events"]), sources,
            str(payload["freshness_assessment"]), TradeWebBias(str(payload["overall_web_bias"])),
            int(payload["confidence"]), datetime.fromisoformat(str(payload["researched_at"])),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _json_default(value):
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)
