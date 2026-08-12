"""Professional, explainable Telegram-ready analysis rendering."""

from __future__ import annotations

from .models import Decision, MarketAnalysis


def render_telegram_analysis(analysis: MarketAnalysis) -> str:
    """Render a recommendation as an analyst briefing, never an order ticket."""

    confidence = analysis.confidence_breakdown.as_dict()
    lines = [
        f"{_icon(analysis.decision)} {analysis.asset} — {analysis.decision.value}",
        f"Confidence: {analysis.confidence}/100 | Regime: {analysis.regime.value.replace('_', ' ').title()}",
        "",
        "ANALYST SUMMARY",
        analysis.summary,
        "",
        "CONFIDENCE BREAKDOWN",
        " | ".join(f"{name.title()}: {value}" for name, value in confidence.items()),
    ]
    _section(lines, "WHY THIS VIEW", (reason.summary for reason in analysis.reasons_for))
    _section(lines, "RISKS / WHY NOT THE OPPOSITE", (reason.summary for reason in analysis.reasons_against))
    _section(lines, "KEY ZONES", (f"{zone.label}: {zone.lower:.5f} – {zone.upper:.5f}" for zone in analysis.zones[:4]))
    if analysis.trade_idea:
        idea = analysis.trade_idea
        lines.extend(["", "MANUAL TRADE IDEA", f"Entry area: {idea.entry_low:.5f} – {idea.entry_high:.5f}", f"Invalidation: {idea.invalidation:.5f}", f"Targets: {', '.join(f'{target:.5f}' for target in idea.targets)}", idea.risk_note])
    _section(lines, "WAIT / INVALIDATION", (*analysis.waiting_conditions, *analysis.invalidation_conditions))
    _section(lines, "DATA QUALITY", analysis.data_quality_notes)
    return "\n".join(lines)


def _section(lines: list[str], title: str, items) -> None:
    content = [item for item in items if item]
    if content:
        lines.extend(["", title, *(f"• {item}" for item in content)])


def _icon(decision: Decision) -> str:
    return {Decision.BUY: "🟢", Decision.SELL: "🔴", Decision.WAIT: "🟡", Decision.NO_TRADE: "⚪"}[decision]
