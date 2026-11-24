from .core import Finding

def evaluate(c):
    metrics = c.paper_metrics
    if metrics.get('open', 0) >= 5:
        return Finding('trade_manager', False, 'PAPER_PORTFOLIO_LIMIT', metrics)
    if c.strategy_id.startswith('instrument_v1_') and '/' in c.symbol and not c.symbol.startswith(('XAU','XAG')):
        base,quote=c.symbol.split('/')
        direction=1 if c.side=='BUY' else -1
        counts=c.portfolio_context.get('currency_direction_counts',{})
        keys=(base+('+' if direction>0 else '-'),quote+('-' if direction>0 else '+'))
        if any(counts.get(k,0)>=2 for k in keys):
            return Finding('trade_manager',False,'SHARED_CURRENCY_EXPOSURE_LIMIT',
                           dict(currency_direction_counts=counts,maximum_same_direction=2))
    return Finding('trade_manager', True, 'PAPER_JOURNAL_MONITORING_NO_BROKER_ACTION', metrics)

