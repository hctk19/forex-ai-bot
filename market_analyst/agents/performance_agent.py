from .core import Finding

def evaluate(c):
    metrics = c.paper_metrics
    if c.strategy_id.startswith('instrument_v1_'):
        cohort=metrics.get('cohort',{})
        return Finding('performance',True,
            'INSTRUMENT_FORWARD_SAMPLE_INSUFFICIENT' if cohort.get('sample',0)<30 else 'MATCHED_COHORT_RESEARCH_ONLY',
            dict(matched_cohort=cohort,automatic_promotion=False,profitability_verified=False,
                 policy='FROZEN_PROFILE_NO_AUTOMATIC_RISK_INCREASE'))
    reason = 'PAPER_SAMPLE_INSUFFICIENT' if metrics.get('sample', 0) < 20 else 'PAPER_STATISTICS_ONLY_NOT_LIVE_EXPECTANCY'
    return Finding('performance', True, reason, metrics)

