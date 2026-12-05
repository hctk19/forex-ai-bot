"""Explicitly simulated notices; these are never live BUY/SELL instructions."""
REQUIRED_AGENTS = frozenset({
    "market_scanner", "strategy", "macro_news", "execution",
    "risk_manager", "trade_manager", "performance",
})

def paper_notification_text(candidate, review, *, trade_id, created_at=None):
    findings = review.get("findings", ())
    names = [f.get("agent") for f in findings]
    if (review.get("decision") != "PAPER_CANDIDATE"
            or review.get("live_trading_allowed") is not False
            or review.get("telegram_live_signal_allowed") is not False
            or review.get("ai_api_required") is not False
            or review.get("blockers")
            or len(names) != 7 or set(names) != REQUIRED_AGENTS
            or not all(f.get("passed") is True for f in findings)
            or review.get("symbol") != candidate.symbol or review.get("side") != candidate.side):
        raise ValueError("Complete paper agent approval required")
    risk = next(f["metrics"] for f in findings if f["agent"] == "risk_manager")
    if not risk.get("paper_quantity") or risk.get("quantity_unit") not in {"MT5_LOT", "IG_CONTRACT", "DEMO_PRICE_UNIT"}:
        raise ValueError("Verified paper quantity required")
    if (candidate.quantity_unit == "DEMO_PRICE_UNIT") != bool(candidate.reference_only):
        raise ValueError("Reference demo quantity mode mismatch")
    from ..market_groups import group_for, LABELS
    lines = [
        "🧪 TEST / PAPER — GERÇEK İŞLEM SİNYALİ DEĞİLDİR",
        f"Grup: {LABELS[group_for(candidate.symbol)]}",
        f"Strateji: {candidate.strategy_id} | kurulum: {candidate.strategy_evidence.get('setup', 'legacy')}",
        f"V3 #{trade_id} | {candidate.symbol} | Simülasyon yönü: {candidate.side}",
        ("PAPER DEMO: gözlenen bid/ask; gecikme, kayma ve komisyon ayrıca belirtilir, broker lotu değildir."
         if review.get('entry_audit',{}).get('cost_evidence',{}).get('applied')
         else "REFERANS DEMO: kapanmış M5 mum; spread/kayma varsayımdır, broker lotu değildir."
         if candidate.reference_only else "Doğrulanmış broker verisiyle paper simülasyon."),
        f"Maliyet modeli: {review.get('entry_audit',{}).get('cost_evidence',{}).get('fill_model','REFERENCE_ASSUMED')} | tam maliyet doğrulanmadı",
        f"Kayıt zamanı (UTC): {created_at or '-'}",
        f"Paper giriş: {risk['entry_reference']}",
        f"SL: {candidate.stop} | TP1: {candidate.target}",
        f"TP2: {candidate.target2 if candidate.target2 is not None else '-'}",
        f"Simülasyon miktarı: {risk['paper_quantity']} {risk['quantity_unit']}",
        f"Maliyet sonrası RR: {risk['net_rr']}",
        "Son karar: 7 kontrol + deterministik supervisor; nihai AI çağrısı yok.",
        *[f"• {f['agent']}: {f['reason']}" for f in findings],
        "Takip: v3_pozisyon_defteri.txt | Broker emri gönderilmedi.",
    ]
    if candidate.strategy_id.startswith('instrument_v1_'):
        e=candidate.strategy_evidence
        lines.extend([f"Profil: {e.get('profile_id')} | {str(e.get('profile_fingerprint',''))[:12]}",
            f"H1 gercek trend: {candidate.trend} | ters yon teyit: {bool(e.get('countertrend'))}",
            f"Haber: {candidate.news_context.get('state')} | kapsam: {candidate.news_context.get('source_coverage',{}).get('available',0)} kaynak"])
        session = e.get('session', {})
        if 'active' in session:
            names = ', '.join(session.get('sessions') or []) or 'profil disi'
            lines.append(f"Seans: {names} | tercih disi: {not session['active']} | likidite: " +
                         ('spreadi izle' if not session['active'] else 'tercih edilen pencere'))
        audit = review.get('entry_audit', {})
        costs=audit.get('cost_evidence') or {}
        lines.append("Maliyet kaniti | spread=" + str(costs.get('spread_observed',False)) +
                     " | komisyon=" + str(costs.get('commission_status','UNKNOWN')) +
                     " | kayma=" + str(costs.get('slippage_status','ASSUMED_NOT_MEASURED')) +
                     " | finansman=" + str(costs.get('financing_status','NOT_MEASURED')) +
                     " | kur=" + str(costs.get('currency_conversion_status','NOT_MEASURED')))
        micro = audit.get('micro_lot_scenario', {})
        if micro:
            lines.append(f"Paper modelinde stop riski: {risk.get('rounded_risk', '-')} | birim: {risk.get('quantity_unit', '-')}")
            estimate = micro.get('stop_usd')
            lines.append(f"0,01 lot stop mesafesi (USD, masraf hariç): {estimate if estimate is not None else 'sözleşme/kur gerekli'} | {micro['source']}")
            if micro.get('gross_planned_rr') is not None:
                if micro.get('scaled_tp2_usd') is not None:
                    lines.append(f"TP1 (0,005 lot) +${micro['scaled_tp1_usd']:.2f} | "
                                 f"TP2 (0,005 lot) +${micro['scaled_tp2_usd']:.2f}")
                lines.append(f"0,01 lot planı (brüt) | stop −${estimate:.2f} | "
                             f"hedefler +${micro['gross_planned_profit_usd']:.2f} | "
                             f"parasal ödül/risk {micro['gross_planned_rr']:.2f}:1")
                if micro.get('lot_eligible') is False:
                    lines.append("0,01 lot bu sözleşmenin minimum lot/adım kuralına uymuyor.")
        lesson = e.get('paper_learning_v1')
        if lesson:
            if 'minimum_sample' in lesson:
                lines.append(f"Öğrenme örneklemi {lesson['sample']}/{lesson['minimum_sample']} | "
                             f"eksik kapanış {lesson['missing']} | karar değişti: " +
                             ('evet' if lesson.get('applied') else 'hayır'))
            if lesson.get('stalled_losses'):
                lines.append(f"0,25R ilerlemeden zararla kapanan: {lesson['stalled_losses']} | örneklem neti: {lesson['net_sample_r']}R")
            lines.append(f"Benzer kapanış: {lesson['sample']} | zarar: {lesson['losses']} | +1R sonrası zarar: {lesson['givebacks']} | ek kırılım teyidi: {lesson['requires_break_close']}")
            lines.append(f"Giriş teyidi: {e.get('entry_variant') or e.get('setup')} | önceki mum sınırı aşıldı: {lesson['break_close']}")
            lines.append(f"Takip: ilk hedef {candidate.target}, geçersizlik {candidate.stop}. Kapanışta önceki mum sınırı ve ilk hedefe ilerlemeyi izle.")
        for item in candidate.news_context.get('articles',[])[:2]:
            lines.append(f"Haber [{item['role']}]: {item['title']} | {item['url']}")
        lines.append("Enstruman modeli ileri demo hipotezidir; skor kazanma olasiligi degildir.")
    return "\n".join(lines)
