"""Kısa ve kanıta dayalı Türkçe Telegram analizi."""

from .models import Decision, MarketAnalysis


def render_telegram_analysis(analysis: MarketAnalysis) -> str:
    confidence = analysis.confidence_breakdown.as_dict()
    lines = [
        f"{_icon(analysis.decision)} {analysis.asset} — {analysis.decision.value}",
        f"Güven: %{analysis.confidence} | Kalite: {analysis.setup_quality.value} | Rejim: {_regime_label(analysis.regime.value)}",
        "", analysis.summary,
    ]
    if analysis.trade_idea:
        idea = analysis.trade_idea
        midpoint = (idea.entry_low + idea.entry_high) / 2
        risk = abs(midpoint - idea.invalidation)
        validation = analysis.trade_plan_validation
        lines.extend(["", f"Giriş: {idea.entry_low:.5f} – {idea.entry_high:.5f}"])
        if idea.reference_price is not None:
            lines.append(
                f"Referans fiyat: {idea.reference_price:.5f} ({idea.reference_price_source})"
            )
        lines.append(f"SL: {idea.invalidation:.5f}")
        if validation:
            lines.append(
                f"SL mesafesi: {validation.stop_distance:.5f} | "
                f"ATR: {validation.stop_atr_multiple:.2f}x | %{validation.stop_percent:.3f}"
            )
        if idea.target_details:
            for index, target in enumerate(idea.target_details, 1):
                lines.extend([
                    f"TP{index}: {target.target_price:.5f} | RR: {target.rr:.2f} | ATR: {target.atr_multiple:.2f}x",
                    f"Kaynak: {target.source_zone}",
                ])
        else:
            for index, target in enumerate(idea.targets, 1):
                rr = abs(target - midpoint) / risk if risk else 0
                lines.append(f"TP{index}: {target:.5f} | RR: {rr:.2f}")
    lines.extend(["", "GÜVEN DAĞILIMI", " | ".join(f"{_confidence_label(name)}: {value}" for name, value in confidence.items())])
    _section(lines, f"NEDEN {_decision_label(analysis.decision)}?", (item.summary for item in analysis.reasons_for[:10]))
    _section(lines, "RİSKLER / ÇELİŞKİLER", (item.summary for item in analysis.reasons_against[:8]))
    _section(lines, "ÖNEMLİ BÖLGELER", (f"{zone.label}: {zone.lower:.5f} – {zone.upper:.5f}" for zone in analysis.zones[:4]))
    _section(lines, "BEKLEME / GEÇERSİZLİK", (*analysis.waiting_conditions, *analysis.invalidation_conditions))
    _section(lines, "VERİ / UYGULAMA", analysis.data_quality_notes)
    if analysis.ai_review:
        review = analysis.ai_review
        lines.extend([
            "", "🤖 AI SON KONTROL",
            f"Karar: {_ai_verdict(review.verdict.value, review.available)}",
            f"AI Güveni: %{review.confidence}",
            "", f"AI Yorumu: {review.summary}",
            f"Karar gerekçesi: {review.decision_reason}",
            f"Teknik: {review.technical_assessment}",
            f"Yapı: {review.structure_assessment}",
            f"Seviyeler: {review.level_assessment}",
            f"Haber / Makro: {review.news_macro_assessment}",
            f"Risk: {review.risk_assessment}",
        ])
        lines.extend(f"⚠️ {warning}" for warning in review.warnings)
    return "\n".join(lines)


def _section(lines, title, items):
    content = [item for item in items if item]
    if content:
        lines.extend(["", title, *(f"• {item}" for item in content)])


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
        "APPROVE": "✅ İŞLEMİ ONAYLIYOR",
        "REJECT": "❌ İŞLEMİ REDDEDİYOR",
        "NO_OPINION": "⚪ GÖRÜŞ BİLDİRMİYOR",
    }.get(value, value)
