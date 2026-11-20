"""Final deterministic agent authority for PAPER only. No AI or order client."""
import logging
from ..models import Decision, SetupQuality
from ..signal_safety import assess_signal_safety, assess_live_execution
from .shadow import observe_analysis

LOG = logging.getLogger("market_analyst.agents")

def finalize_candidate(analysis, execution, *, now, journal, calendar_batch=None,
                       related_events=(), news_sources_verified=False, snapshot=None):
    if analysis.decision not in {Decision.BUY, Decision.SELL}:
        return None
    from ..market_groups import group_for, group_blockers
    def blocked(reasons, details=None):
        result = dict(symbol=analysis.asset, side=analysis.decision.value,
                      decision="WAIT", blockers=list(reasons), findings=[],
                      live_trading_allowed=False, telegram_live_signal_allowed=False,
                      ai_api_required=False, paper_opened=False,
                      market_group=group_for(analysis.asset), reference_diagnostics=details or {})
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
    if not safety.passed or safety.hard_blockers or (safety.soft_flags and not _resolved_context(analysis, safety.soft_flags)):
        return blocked(["UNRESOLVED_CONTEXT_RISK", *safety.hard_blockers, *safety.soft_flags])
    from .reference_demo import enabled, build_candidate, ReferenceInputError
    if enabled():
        from .supervisor import review_candidate
        try:
            candidate = build_candidate(
                analysis, snapshot, now=now, calendar_batch=calendar_batch,
                related_events=related_events, news_sources_verified=news_sources_verified,
                journal=journal,
            )
        except (ValueError, TypeError, AttributeError, KeyError, IndexError) as exc:
            if isinstance(exc, ReferenceInputError):
                return blocked([exc.code], exc.details)
            return blocked(["REFERENCE_DEMO_INPUT_UNAVAILABLE", type(exc).__name__])
        group_reasons, policy = group_blockers(candidate, analysis)
        if group_reasons:
            return blocked(group_reasons, policy)
        result = review_candidate(candidate)
        result['market_group'] = group_for(candidate.symbol)
        result['group_policy'] = policy
        # Preserve the actual decision evidence for later loss analysis. The
        # legacy analyses table contains only the separate live-signal path.
        from ..models import Timeframe
        bar = snapshot.get(Timeframe.M5).candles[-1]
        result['entry_audit'] = {
            'reference_candle_at': bar.timestamp.isoformat(),
            'reference_close': float(bar.close),
            'reference_age_seconds': candidate.quote_age_seconds,
            'atr': candidate.atr, 'trend': candidate.trend,
            'quality': analysis.setup_quality.value,
            'confidence': analysis.confidence,
            'planned_entry': candidate.entry,
            'simulated_entry': candidate.ask if candidate.side == 'BUY' else candidate.bid,
            'assumed_costs': True,
            'timeframe_candles': candidate.entry_context,
            'trend_alignment_score': analysis.review_context.get('trend_alignment_score'),
            'trend_opposing_weight': analysis.review_context.get('trend_opposing_weight'),
        }
        result["paper_opened"] = journal.open(candidate, result, now, queue_notification=True)
        if result['decision']=='PAPER_CANDIDATE' and not result['paper_opened']:
            result['decision']='WAIT'
            result['blockers']=[journal.last_admission_reason or 'PAPER_ADMISSION_BLOCKED']
        journal.record_review(result, now)
        if result["paper_opened"]:
            journal.consider_team_experiments(candidate, result, now)
        LOG.info("V3_AGENT_TEAM | symbol=%s | mode=%s | messages=%s | paper_opened=%s",
                 candidate.symbol, result["collaboration"]["mode"],
                 len(result["collaboration"]["rounds"][1]["messages"]), result["paper_opened"])
    else:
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

def _resolved_context(analysis, flags):
    """Resolve only already-confirmed HTF target/watch timing; never waive math."""
    allowed = {"TARGET_MICRO_ZONE_BYPASS", "CONFIRMED_WATCH_BREAKOUT"}
    if not flags or any(str(flag).split(":", 1)[0] not in allowed for flag in flags):
        return False
    context = analysis.review_context
    validation = getattr(analysis, "trade_plan_validation", None)
    try:
        return bool(
            analysis.confidence >= 64 and validation is not None and validation.is_valid
            and validation.tp_rr_values and validation.tp_rr_values[0] >= 1.5
            and float(context.get("trend_alignment_score", 0)) >= 90
            and float(context.get("trend_dominant_weight", 0)) >= 80
            and float(context.get("trend_opposing_weight", 100)) <= 10
            and context.get("confirmation_tier") in {"NORMAL_CONFIRMATION", "STRONG_CONFIRMATION"}
            and str(context.get("target_micro_zone_selected_source", "")).startswith(
                ("M15 ", "H1 ", "H4 ", "Daily ", "Weekly "))
        )
    except (TypeError, ValueError):
        return False


