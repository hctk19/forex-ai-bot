"""Deterministic supervisor: never turns an unavailable AI review into live approval."""
from dataclasses import asdict
from .core import Candidate, Finding
from . import market_scanner, strategy_agent, macro_news_agent, execution_agent, risk_manager, trade_manager, performance_agent

def review_candidate(candidate: Candidate) -> dict:
    findings = []
    for agent in (market_scanner, strategy_agent, macro_news_agent,
                  execution_agent, risk_manager, trade_manager, performance_agent):
        try:
            finding = agent.evaluate(candidate)
        except (TypeError, ValueError, AttributeError, OverflowError, ZeroDivisionError):
            # Invalid external data must remain a blocked paper decision.
            finding = Finding(agent.__name__.rsplit('.', 1)[-1], False,
                              'INVALID_AGENT_INPUT')
        findings.append(finding)
    blockers = [f.reason for f in findings if not f.passed]
    from .team import feedback_round
    return {
        "symbol": candidate.symbol,
        "side": candidate.side,
        "decision": "PAPER_CANDIDATE" if not blockers else "WAIT",
        "live_trading_allowed": False,
        "telegram_live_signal_allowed": False,
        "ai_api_required": False,
        "blockers": blockers,
        "findings": [asdict(f) for f in findings],
        "collaboration": feedback_round(candidate, findings),
        **({"reference_only": True} if candidate.reference_only else {}),
    }

