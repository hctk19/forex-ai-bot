"""Deterministic supervisor: never turns an unavailable AI review into live approval."""
from dataclasses import asdict
from .core import Candidate, Finding
from . import market_scanner, strategy_agent, macro_news_agent, execution_agent, risk_manager, trade_manager, performance_agent

def review_candidate(candidate: Candidate) -> dict:
    findings = []
    for agent, role in ((market_scanner, 'market_scanner'), (strategy_agent, 'strategy'),
                        (macro_news_agent, 'macro_news'), (execution_agent, 'execution'),
                        (risk_manager, 'risk_manager'), (trade_manager, 'trade_manager'),
                        (performance_agent, 'performance')):
        try:
            finding = agent.evaluate(candidate)
            if (not isinstance(finding, Finding) or finding.agent != role
                    or type(finding.passed) is not bool
                    or not isinstance(finding.reason, str) or not finding.reason.strip()
                    or not isinstance(finding.metrics, dict)):
                finding = Finding(role, False, 'INVALID_AGENT_REPORT')
        except (TypeError, ValueError, AttributeError, OverflowError, ZeroDivisionError):
            # Invalid external data must remain a blocked paper decision.
            finding = Finding(role, False,
                              'INVALID_AGENT_INPUT')
        except Exception:
            # Isolate a failed role; preserve the remaining reports and refuse entry.
            # Process-control exceptions (KeyboardInterrupt/SystemExit) still propagate.
            finding = Finding(role, False, 'AGENT_EVALUATION_FAILED')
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

