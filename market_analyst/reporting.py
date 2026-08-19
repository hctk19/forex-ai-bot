"""Kısa, kanıta dayalı ve doğal Türkçe Telegram analizi."""

from __future__ import annotations

import re

from .assets import get_asset_profile
from .models import (
    Decision, MarketAnalysis, TradeAIVerdict, TradeWebResearchStatus,
)


def render_telegram_analysis(analysis: MarketAnalysis) -> str:
    precision = _precision(analysis.asset)
    confidence = analysis.confidence_breakdown.as_dict()
    rejected = bool(
        analysis.ai_review and analysis.ai_review.verdict in {
            TradeAIVerdict.REJECT, TradeAIVerdict.NO_OPINION,
        }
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


def _render_ai(lines: list[str], analysis: MarketAnalysis) -> None:
    review = analysis.ai_review
    research = analysis.web_research or review.web_research
    lines.extend([
        "", "🤖 AI SON KONTROL",
        f"{_ai_verdict(review.verdict.value, review.available)} | AI Güveni: %{review.confidence}",
        "", "KISA YORUM",
        _natural_commentary(review.summary, review.decision_reason),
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
