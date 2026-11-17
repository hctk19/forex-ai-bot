"""Final deterministic agent authority for PAPER only. No AI or order client."""
import logging
from ..models import Decision, SetupQuality
from ..signal_safety import assess_signal_safety, assess_live_execution
from .shadow import observe_analysis

LOG = logging.getLogger("market_analyst.agents")

def finalize_candidate(analysis, execution, *, now, journal, calendar_batch=None,
                       related_events=(), news_sources_verified=False):
    if analysis.decision not in {Decision.BUY, Decision.SELL}:
        return None
    def blocked(reasons):
        result = dict(symbol=analysis.asset, side=analysis.decision.value,
                      decision="WAIT", blockers=list(reasons), findings=[],
                      live_trading_allowed=False, telegram_live_signal_allowed=False,
                      ai_api_required=False, paper_opened=False)
        if journal is not None:
            journal.record_review(result, now)
        LOG.info("V3_FINAL_GATE | symbol=%s | result=WAIT | blockers=%s",
                 analysis.asset, ",".join(result["blockers"]))
        return result
    if journal is None:
        return blocked(["PAPER_JOURNAL_UNAVAILABLE"])
    if analysis.setup_quality not in {SetupQuality.A, SetupQuality.A_PLUS}:
        return blocked(["QUALITY_THRESHOLD"])
    safety = assess_signal_safety(analysis)
    # Former AI-only exceptions are rejected, not silently converted to approvals.
    if not safety.passed or safety.hard_blockers or safety.soft_flags:
        return blocked(["UNRESOLVED_CONTEXT_RISK", *safety.hard_blockers, *safety.soft_flags])
    live = assess_live_execution(analysis, execution, now=now)
    if not live.passed or live.details.get("manual_price_verification_required"):
        return blocked(["FINAL_EXECUTION_UNVERIFIED", *live.blockers])
    result = observe_analysis(
        analysis, execution, now=now, calendar_batch=calendar_batch,
        related_events=related_events, news_sources_verified=news_sources_verified,
        journal=journal, queue_notification=True,
    )
    LOG.info("V3_FINAL_GATE | symbol=%s | result=%s | paper_opened=%s | live_allowed=false",
             analysis.asset, result["decision"] if result else "WAIT",
             bool(result and result.get("paper_opened")))
    return result
