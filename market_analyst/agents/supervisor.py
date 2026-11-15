"""Deterministic supervisor: never turns an unavailable AI review into live approval."""
from dataclasses import asdict
from .core import Candidate
from . import market_scanner, strategy_agent, macro_news_agent, execution_agent, risk_manager, trade_manager, performance_agent

def review_candidate(candidate: Candidate) -> dict:
    findings = [
        market_scanner.evaluate(candidate),
        strategy_agent.evaluate(candidate),
        macro_news_agent.evaluate(candidate),
        execution_agent.evaluate(candidate),
        risk_manager.evaluate(candidate),
        trade_manager.evaluate(candidate),
        performance_agent.evaluate(candidate),
    ]
    blockers = [f.reason for f in findings if not f.passed]
    return {
        "symbol": candidate.symbol,
        "side": candidate.side,
        "decision": "PAPER_CANDIDATE" if not blockers else "WAIT",
        "live_trading_allowed": False,
        "telegram_live_signal_allowed": False,
        "ai_api_required": False,
        "blockers": blockers,
        "findings": [asdict(f) for f in findings],
    }
