"""Kısa, kanıta dayalı ve doğal Türkçe Telegram analizi."""

from __future__ import annotations

import re

from .assets import get_asset_profile
from .execution_distance import instrument_distance_unit
from .models import (
    Decision, MarketAnalysis, TradeAIVerdict, TradeWebResearchStatus,
)


def render_telegram_analysis(analysis: MarketAnalysis) -> str:
    precision = _precision(analysis.asset)
    confidence = analysis.confidence_breakdown.as_dict()
    context = analysis.review_context if isinstance(analysis.review_context, dict) else {}
    quota_advisory_override = context.get("forced_quota_ai_advisory_override") is True
    rejected = bool(
        analysis.ai_review and analysis.ai_review.verdict in {
            TradeAIVerdict.REJECT, TradeAIVerdict.NO_OPINION,
        } and not quota_advisory_override
    )
    headline = (
        f"⛔ {analysis.asset} — {analysis.decision.value} ADAYI (AKSİYON ALMA)"
        if rejected else f"{_icon(analysis.decision)} {analysis.asset} — {analysis.decision.value}"
    )
    lines = [
        headline,
        f"Güven: %{analysis.confidence} | Kalite: {analysis.setup_quality.value} | Rejim: {_regime_label(analysis.regime.value)}",
    ]
    actionable = (
        analysis.decision in {Decision.BUY, Decision.SELL}
        and analysis.trade_idea is not None and not rejected
    )
    if actionable:
        return _render_actionable_analysis(analysis, precision, headline)
    if actionable and analysis.ai_review:
        lines.append(
            f"AI: {analysis.ai_review.verdict.value} | Güven: %{analysis.ai_review.confidence}"
        )
    if analysis.trade_idea:
        idea = analysis.trade_idea
        midpoint = (idea.entry_low + idea.entry_high) / 2
        risk = abs(midpoint - idea.invalidation)
        validation = analysis.trade_plan_validation
        lines.extend([
            "", "KRİTİK İŞLEM ÖZETİ",
            f"Giriş: {_price(idea.entry_low, precision)} – {_price(idea.entry_high, precision)}",
        ])
        if idea.reference_price is not None:
            lines.append(f"Referans fiyat: {_price(idea.reference_price, precision)} ({idea.reference_price_source})")
        lines.append(f"SL: {_price(idea.invalidation, precision)}")
        if validation:
            lines.append(
                f"SL mesafesi: {_price(validation.stop_distance, precision)} | "
                f"ATR: {validation.stop_atr_multiple:.2f}x | %{validation.stop_percent:.3f}"
            )
        if idea.target_details:
            for index, target in enumerate(idea.target_details, 1):
                lines.extend([
                    f"TP{index}: {_price(target.target_price, precision)} | RR: {target.rr:.2f} | ATR: {target.atr_multiple:.2f}x",
                    f"Kaynak: {target.source_zone}",
                ])
        else:
            for index, target in enumerate(idea.targets, 1):
                rr = abs(target - midpoint) / risk if risk else 0
                lines.append(f"TP{index}: {_price(target, precision)} | RR: {rr:.2f}")
    lines.extend(["", analysis.summary])
    lines.extend(["", "GÜVEN DAĞILIMI", " | ".join(
        f"{_confidence_label(name)}: {value}" for name, value in confidence.items()
    )])
    _section(lines, f"NEDEN {_decision_label(analysis.decision)}?", (item.summary for item in analysis.reasons_for[:10]))
    _section(lines, "RİSKLER / ÇELİŞKİLER", (item.summary for item in analysis.reasons_against[:8]))
    _section(lines, "ÖNEMLİ BÖLGELER", (
        f"{zone.label}: {_price(zone.lower, precision)} – {_price(zone.upper, precision)}"
        for zone in analysis.zones[:4]
    ))
    _section(lines, "BEKLEME / GEÇERSİZLİK", (*analysis.waiting_conditions, *analysis.invalidation_conditions))
    _section(lines, "VERİ / UYGULAMA", analysis.data_quality_notes)
    if analysis.ai_review:
        _render_ai(lines, analysis)
    return "\n".join(lines)


def _render_actionable_analysis(
    analysis: MarketAnalysis, precision: int, headline: str,
) -> str:
    """Render only the compact information needed to act on an approved plan."""
    idea = analysis.trade_idea
    validation = analysis.trade_plan_validation
    review = analysis.ai_review
    context = dict(analysis.review_context) if isinstance(analysis.review_context, dict) else {}
    live = context.get("live_execution")
    live = live if isinstance(live, dict) else {}
    execution_mode = live.get("execution_mode")
    delayed_stream_manual = execution_mode == "IG_DELAYED_STREAM_MANUAL_VERIFY"
    manual_m5 = execution_mode in {
        "IG_CLOSED_M5_MANUAL_VERIFY", "FX_CLOSED_M5_MANUAL_VERIFY",
        "IG_DELAYED_STREAM_MANUAL_VERIFY",
    }
    fx_manual_m5 = execution_mode == "FX_CLOSED_M5_MANUAL_VERIFY"
    profile = get_asset_profile(analysis.asset)
    unit_size, unit = instrument_distance_unit(analysis.asset, profile)
    reference = live.get("fill_price") if live.get("fill_price") is not None else idea.reference_price if idea.reference_price is not None else (
        idea.entry_low + idea.entry_high
    ) / 2
    stop_distance = abs(float(reference) - idea.invalidation)
    stop_atr = (
        stop_distance / idea.setup_atr if idea.setup_atr else 0.0
    )
    ai_verdict = review.verdict.value if review is not None else "KULLANILAMADI"
    ai_confidence = review.confidence if review is not None else 0
    quota_advisory_override = context.get("forced_quota_ai_advisory_override") is True
    if quota_advisory_override and review is not None:
        ai_line = f"AI: ⚠️ {ai_verdict} | %{ai_confidence} | KOTA İÇİN DANIŞMAN, VETO DEĞİL"
    else:
        ai_icon = "✅" if review and review.verdict == TradeAIVerdict.APPROVE else "⚪"
        ai_line = (
            f"AI: {ai_icon} {ai_verdict} | %{ai_confidence}"
            if review is not None else "AI: KAPALI | Deterministik sıkı mod"
        )
    lines = [
        headline,
        f"Güven: %{analysis.confidence} | Kalite: {analysis.setup_quality.value} | "
        f"Rejim: {_regime_label(analysis.regime.value)}",
        ai_line,
        "",
        f"Giriş: {_price(idea.entry_low, precision)} – {_price(idea.entry_high, precision)}",
        f"Referans: {_price(float(reference), precision)} | "
        f"{'IG gecikmeli stream referansı' if delayed_stream_manual else 'FX tamamlanmış M5 kapanışı' if fx_manual_m5 else 'IG tamamlanmış M5 kapanışı' if manual_m5 else 'IG canlı işlem fiyatı' if live else idea.reference_price_source}",
        f"SL: {_price(idea.invalidation, precision)} | "
        f"{stop_distance / unit_size:.1f} {unit} | {stop_atr:.2f} ATR",
        "",
    ]
    if context.get("capital_protection_mode") is True:
        risk_percent = float(context.get("recommended_risk_percent") or 0.0)
        risk_tier = str(context.get("risk_tier") or "TEMKİNLİ")
        strategy_version = str(context.get("strategy_version") or "strict")
        protection_lines = [
            "🛡️ SERMAYE KORUMA MODU",
            f"Strateji: {strategy_version} | Risk kademesi: {risk_tier} | Önerilen özsermaye riski: %{risk_percent:.2f}",
            "Lotu sabit seçme; IG'deki güncel giriş-SL mesafesine göre hesapla.",
        ]
        if context.get("paper_only") is True:
            protection_lines.extend([
                "🧪 SADECE DEMO / KAĞIT TAKİP",
                "Bu sinyalle gerçek para işlemi açma; performans doğrulama örneklemine kaydediliyor.",
            ])
        protection_lines.append("")
        lines[3:3] = protection_lines
    if context.get("forced_daily_quota") is True:
        quota_mode = context.get("forced_quota_mode")
        quota_warning = (
            "Yakın karşıt bölge teyidi beklenmeden uzak hedef kullanıldı."
            if quota_mode == "FAR_TARGET"
            else "Profil minimumunun altında kontrollü gerçek yapısal hedef kullanıldı."
        )
        lines[3:3] = [
            "⚠️ ZORUNLU GÜNLÜK KOTA SİNYALİ",
            f"{quota_warning} Normal A/A+ sinyalden daha yüksek risklidir; lotu düşük tut.",
            "",
        ]
    if manual_m5:
        quote_age = live.get("quote_age_seconds")
        lines.extend([
            (
                "⚠️ IG CANLI KOTASYONU ALINAMADI"
                if fx_manual_m5 else "⚠️ IG CANLI FİYATI GECİKMELİ"
            ),
            (
                "Bu referans gecikmeli IG PRICE stream orta fiyatıdır; güncel canlı bid/ask veya spread teyidi değildir."
                if delayed_stream_manual else
                "Bu referans yalnız tamamlanmış M5 kapanışıdır; canlı bid/ask veya spread teyidi değildir."
            ),
            "İşlem açmadan önce IG ekranında güncel fiyatın giriş bandında olduğunu ve spreadi mutlaka doğrula.",
            (
                f"Gecikmeli stream referans yaşı: {float(quote_age):.1f} sn"
                if delayed_stream_manual else f"M5 kapanış yaşı: {float(quote_age):.1f} sn"
            ),
            "",
        ])
    elif live:
        quote_age = live.get("quote_age_seconds")
        lines.extend([
            f"IG anlık: Bid {_price(float(live['bid']), precision)} | "
            f"Ask {_price(float(live['ask']), precision)}",
            f"İşlem fiyatı: {_price(float(reference), precision)} | "
            f"{analysis.decision.value}={'Ask' if analysis.decision == Decision.BUY else 'Bid'} | "
            f"fiyat yaşı {float(quote_age):.1f} sn",
            f"IG spread: {float(live.get('spread') or 0) / unit_size:.1f} {unit}",
            "",
        ])
    if idea.target_details:
        targets = idea.target_details[:3]
        for index, target in enumerate(targets, 1):
            distance = abs(target.target_price - float(reference))
            rr = distance / stop_distance if stop_distance else 0.0
            lines.append(
                f"TP{index}: {_price(target.target_price, precision)} | "
                f"{distance / unit_size:.1f} {unit} | RR {rr:.2f}"
            )
    else:
        risk = stop_distance
        for index, target in enumerate(idea.targets[:3], 1):
            distance = abs(target - reference)
            rr = distance / risk if risk else 0.0
            lines.append(
                f"TP{index}: {_price(target, precision)} | "
                f"{distance / unit_size:.1f} {unit} | RR {rr:.2f}"
            )
    reasons = [item.summary for item in analysis.reasons_for[:6] if item.summary]
    if reasons:
        lines.extend([
            "", f"NEDEN {_decision_label(analysis.decision)}?",
            *(f"• {item}" for item in reasons),
        ])
    if review is not None:
        lines.extend([
            "", "🤖 AI KISA YORUM",
            _short_ai_comment(review),
        ])
    else:
        lines.extend([
            "", "🛡️ SON GÜVENLİK KONTROLÜ",
            "OpenAI çağrısı yapılmadı. Sinyal; sıkı trend/uzama/stop kontrolleri ve son IG bid/ask yürütme kapısından geçti.",
        ])
    return "\n".join(lines)


def _short_ai_comment(review) -> str:
    if review is None:
        return "AI son kontrolü kullanılamadı."
    source_texts = (
        getattr(review, "holistic_assessment", ""),
        review.summary,
        review.decision_reason,
        review.news_macro_assessment,
        review.risk_assessment,
    )
    sentences: list[str] = []
    for source in source_texts:
        for sentence in _sentences(str(source or "")):
            clean = re.sub(r"(?:https?://|www\.)\S+", "", sentence).strip()
            clean = re.sub(r"\[[^\]]*(?:source|kaynak|citation)[^\]]*\]", "", clean, flags=re.I).strip()
            if clean:
                sentences.append(clean if len(clean) <= 240 else clean[:237].rstrip() + "…")
    selected = _unique(sentences)[:3]
    return " ".join(selected) or "AI değerlendirmesi kısa bir yorum üretemedi."


def _render_ai(lines: list[str], analysis: MarketAnalysis) -> None:
    review = analysis.ai_review
    research = analysis.web_research or review.web_research
    lines.extend([
        "", "🤖 AI SON KONTROL",
        f"{_ai_verdict(review.verdict.value, review.available)} | AI Güveni: %{review.confidence}",
        f"Zamanlama: {getattr(review, 'timing', 'UNKNOWN')} | "
        f"Kanıt dengesi: {getattr(review, 'evidence_balance', 'UNKNOWN')}",
        "", "KISA YORUM",
        _natural_commentary(
            getattr(review, "holistic_assessment", "") or review.summary,
            review.decision_reason,
        ),
        "", "🌐 GÜNCEL ARAŞTIRMA",
    ])
    if research is None:
        lines.append("⚠️ Güncel web araştırması kullanılmadı.")
    elif research.status == TradeWebResearchStatus.UNAVAILABLE:
        lines.append("⚠️ Güncel web araştırmasına erişilemedi.")
    elif research.status == TradeWebResearchStatus.NO_RELEVANT_CURRENT_INFO:
        lines.append("• Setup'ı değiştirecek güncel bir gelişme bulunmadı.")
        if research.freshness_assessment:
            lines.append(_first_sentence(research.freshness_assessment))
    else:
        lines.append(_first_sentence(research.summary))
        for item in research.supports_trade[:1]:
            lines.append(f"✅ {item}")
        for item in research.contradicts_trade[:1]:
            lines.append(f"⚠️ {item}")

    validation = analysis.trade_plan_validation
    lines.extend(["", "SEVİYE KONTROLÜ"])
    lines.append(
        f"{'✅' if review.levels_plausible else '⚠️'} Seviyeler: "
        f"{_first_sentence(review.level_assessment)}"
    )
    if validation:
        lines.append(
            f"{'✅' if review.risk_acceptable else '⚠️'} Risk: "
            f"SL {validation.stop_atr_multiple:.2f}x ATR | minimum RR {validation.minimum_rr:.2f}"
        )

    trader_plan = []
    if getattr(review, "entry_instruction", ""):
        trader_plan.append(f"Giriş: {review.entry_instruction}")
    if getattr(review, "hold_instruction", ""):
        trader_plan.append(f"Tut: {review.hold_instruction}")
    if getattr(review, "exit_instruction", ""):
        trader_plan.append(f"Çıkış: {review.exit_instruction}")
    if getattr(review, "invalidation_instruction", ""):
        trader_plan.append(f"İptal: {review.invalidation_instruction}")
    if getattr(review, "rr_assessment", ""):
        trader_plan.append(f"RR: {review.rr_assessment}")
    _section(lines, "AI TRADE PLANI", trader_plan)

    supports = _unique([
        *(research.supports_trade if research else ()),
        *(item.summary for item in analysis.reasons_for),
    ])[:3]
    risks = _unique([
        *(research.contradicts_trade if research else ()),
        *(research.critical_risks if research else ()),
        *review.warnings,
        *(item.summary for item in analysis.reasons_against),
    ])[:4]
    _section(lines, "ANA DESTEKLER", supports)
    _section(lines, "ANA RİSKLER", risks)
    if research and research.source_items:
        _section(lines, "KAYNAKLAR", (
            f"{item.publisher} — {_short_title(item.title)}" for item in research.source_items[:5]
        ))
    lines.extend(["", "AI SONUÇ", _ai_conclusion(review)])


def _natural_commentary(summary: str, decision_reason: str) -> str:
    sentences = _sentences(summary) + _sentences(decision_reason)
    return " ".join(_unique(sentences)[:4]) or "AI değerlendirmesi kısa bir yorum üretemedi."


def _ai_conclusion(review) -> str:
    if not review.available:
        return "Güncel AI kontrolü tamamlanamadığı için bu adaya temkinli yaklaşırım."
    if review.verdict == TradeAIVerdict.APPROVE and review.levels_plausible and review.risk_acceptable:
        return "Plan alınabilir görünüyor; girişten önce spread ve tetik teyidi yine kontrol edilmeli."
    if review.verdict == TradeAIVerdict.REJECT:
        return "Ben bu adayı işlem sinyali olarak kullanmazdım."
    return "Yeterli son teyit olmadığı için bu adayı pas geçerdim."


def _section(lines, title, items):
    content = [item for item in items if item]
    if content:
        lines.extend(["", title, *(f"• {item}" for item in content)])


def _sentences(value: str) -> list[str]:
    return [item.strip() for item in re.split(r"(?<=[.!?])\s+", value.strip()) if item.strip()]


def _first_sentence(value: str) -> str:
    sentences = _sentences(value)
    return sentences[0] if sentences else value.strip()


def _unique(items) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item).strip()
        key = text.casefold()
        if text and key not in seen:
            seen.add(key)
            result.append(text)
    return result


def _short_title(value: str) -> str:
    clean = re.sub(r"\s+", " ", value).strip()
    return clean if len(clean) <= 90 else clean[:87].rstrip() + "…"


def _precision(symbol: str) -> int:
    try:
        return get_asset_profile(symbol).precision
    except ValueError:
        return 5


def _price(value: float, precision: int) -> str:
    return f"{value:.{precision}f}"


def _icon(decision):
    return {Decision.BUY: "🟢", Decision.SELL: "🔴", Decision.WAIT: "🟡", Decision.NO_TRADE: "⚪"}[decision]


def _decision_label(decision):
    return {Decision.BUY: "ALIŞ", Decision.SELL: "SATIŞ", Decision.WAIT: "BEKLE", Decision.NO_TRADE: "İŞLEM YOK"}[decision]


def _regime_label(value):
    return {
        "strong_trend": "Güçlü trend", "weak_trend": "Zayıf trend", "range": "Yatay piyasa",
        "compression": "Sıkışma", "expansion": "Genişleme", "mean_reversion": "Ortalamaya dönüş",
        "news_driven": "Haber odaklı", "manipulation": "Manipülasyon", "breakout": "Kırılım",
        "accumulation": "Birikim", "distribution": "Dağıtım", "unknown": "Belirsiz",
    }.get(value, value)


def _confidence_label(value):
    return {
        "technical": "Teknik", "macro": "Makro", "news": "Haber", "liquidity": "Likidite",
        "trend": "Trend", "execution": "Uygulama", "structure": "Yapı", "volatility": "Volatilite",
        "correlation": "Korelasyon", "session": "Seans",
    }.get(value, value)


def _ai_verdict(value: str, available: bool) -> str:
    if not available:
        return "⚪ AI İNCELEMESİ KULLANILAMADI / ZORUNLU DEĞİL"
    return {
        "APPROVE": "✅ ONAYLANDI", "REJECT": "❌ REDDEDİLDİ",
        "NO_OPINION": "⚪ GÖRÜŞ YOK",
    }.get(value, value)
