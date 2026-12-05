"""Paper entry feedback and contract-specific exposure scenarios."""
from contextlib import closing
from dataclasses import replace
import json
import math
import os
import sqlite3


def prior_closes(path, candidate, at, fill_model):
    # Use only outcomes already known at decision time, from comparable fills.
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute("""
            SELECT id, net_r, mfe_r, excursion_bars FROM v3_paper_trades
            WHERE symbol=? AND side=? AND status='CLOSED' AND net_r IS NOT NULL
              AND julianday(closed_at)<=julianday(?)
              AND CASE WHEN json_valid(review_json) THEN json_extract(review_json,'$.strategy_id') END=?
              AND (? IS NULL OR CASE WHEN json_valid(review_json) THEN
                    json_extract(review_json,'$.strategy_evidence.paper_rules_revision') END=?)
              AND coalesce(CASE WHEN json_valid(review_json) THEN json_extract(review_json,'$.entry_audit.cost_evidence.fill_model') END,
                           'REFERENCE_ASSUMED')=?
            ORDER BY julianday(closed_at) DESC, id DESC LIMIT 60
        """, (candidate.symbol, candidate.side, at.isoformat(), candidate.strategy_id, candidate.strategy_evidence.get('paper_rules_revision'),
              candidate.strategy_evidence.get('paper_rules_revision'),fill_model))
        return rows.fetchall()


def cohort_evidence(path, candidate, at, fill_model):
    from .market_groups import group_for
    counts=[0,0,0,0,0]
    peers=[]
    setup=candidate.strategy_evidence.get('setup')
    with closing(sqlite3.connect(path)) as db:
        rows=db.execute("""SELECT id,symbol,side,review_json FROM v3_paper_trades
            WHERE status='CLOSED' AND net_r IS NOT NULL AND json_valid(review_json)
            AND julianday(closed_at)<=julianday(?) ORDER BY julianday(closed_at) DESC,id DESC""",(at.isoformat(),))
        for tid,symbol,side,raw in rows:
            review=json.loads(raw)
            model=review.get('entry_audit',{}).get('cost_evidence',{}).get('fill_model','REFERENCE_ASSUMED')
            if symbol!=candidate.symbol:
                if (setup and side==candidate.side and model==fill_model and len(peers)<40
                        and group_for(symbol)==group_for(candidate.symbol)
                        and review.get('strategy_evidence',{}).get('setup')==setup):
                    peers.append(tid)
                continue
            counts[0]+=1
            if side!=candidate.side:continue
            counts[1]+=1
            if candidate.strategy_id!=review.get('strategy_id'):continue
            counts[2]+=1
            if model!=fill_model:continue
            counts[3]+=1
            counts[4]+=int(review.get('strategy_evidence',{}).get('paper_rules_revision')==candidate.strategy_evidence.get('paper_rules_revision'))
    return dict(counts=dict(zip(('symbol','side','strategy','fill','revision'),counts)),family_research_only_ids=peers)


def apply_lessons(candidate, rows, last, previous):
    side = 1 if candidate.side == 'BUY' else -1
    confirmed = side * (last.close - (previous.high if side == 1 else previous.low)) > 0
    losses = sum(r < 0 for _, r, _, _ in rows)
    givebacks = sum(r < 0 and bool(n) and mfe is not None and mfe >= 1
                    for _, r, mfe, n in rows)
    strict = len(rows) >= 5 and sum(x[1] for x in rows) < 0 and losses * 3 >= len(rows) * 2
    lesson = dict(trade_ids=[x[0] for x in rows], sample=len(rows), losses=losses,
                  givebacks=givebacks, requires_break_close=strict, break_close=confirmed,
                  action='WAIT_FOR_BREAK_CLOSE' if strict and not confirmed else 'USE_PLAN')
    # Distinguish failed entries from trades that advanced before giving back gains.
    stalled = sum(r < 0 and bool(n) and mfe is not None and 0 <= mfe < .25
                  for _, r, mfe, n in rows)
    lesson.update(stalled_losses=stalled, net_sample_r=round(sum(x[1] for x in rows), 4))
    if strict and stalled * 2 >= len(rows) and confirmed:
        span = last.high - last.low
        edge = last.high - last.close if side == 1 else last.close - last.low
        if span <= 0 or edge > .25 * span:
            lesson['action'] = 'WAIT_FOR_STRONG_BREAK_CLOSE'
            return replace(candidate, strategy_evidence={**candidate.strategy_evidence,
                           'paper_learning_v1':lesson}), True
    # Preserve the structural level as the runner. Risk and group reviewers
    # validate the revised first target again at the executable quote.
    from .market_groups import group_policy
    from .instrument_profiles import get_profile
    if (len(rows) >= 5 and givebacks >= 3 and sum(x[1] for x in rows) < 0
            and (not strict or confirmed)):
        fill = max(candidate.entry,candidate.ask) if side == 1 else min(candidate.entry,candidate.bid)
        friction = candidate.estimated_slippage + candidate.extra_cost_price_units
        risk = side * (fill-candidate.stop) + friction
        first_r = max(2.0, get_profile(candidate.symbol).minimum_rr + .25,
                      group_policy(candidate.symbol)['minimum_rr'] + .25)
        reward = side*(candidate.target-fill)-friction
        if risk > 0 and reward > 2*first_r*risk:
            first = fill + side*(first_r*risk+friction)
            lesson.update(action='STAGE_FIRST_EXIT', initial_target=candidate.target,
                          first_target=first, first_target_rr=first_r)
            candidate = replace(candidate,target=first,target2=candidate.target,
                                strategy_evidence={**candidate.strategy_evidence,
                                  'net_rr':first_r,'target_source':'MATCHED_PAPER_GIVEBACKS'})
    return replace(candidate, strategy_evidence={**candidate.strategy_evidence,
                   'paper_learning_v1':lesson}), strict and not confirmed


def validated_lessons(candidate, rows, last, previous):
    proposed, wait = apply_lessons(candidate, rows, last, previous)
    lesson = dict(proposed.strategy_evidence['paper_learning_v1'])
    ready = len(rows) >= 40
    lesson.update(minimum_sample=40, missing=max(0, 40-len(rows)),
                  proposed_action=lesson['action'], applied=ready and lesson['action'] != 'USE_PLAN')
    if not ready:
        lesson.update(action='KEEP_BASELINE', validation='INSUFFICIENT_SAMPLE',
                      experiment='MATCHED_EXIT_TRIALS', requires_break_close=False)
        proposed, wait = candidate, False
    return replace(proposed, strategy_evidence={**proposed.strategy_evidence,
                   'paper_learning_v1':lesson}), wait


def micro_lot(candidate, risk):
    """USD stop-distance scenario for 0.01 lot; never infer contracts from margin."""
    symbol = candidate.symbol
    move = abs(risk['entry_reference'] - candidate.stop)
    base, _, quote = symbol.partition('/')
    source = 'STANDARD_FX_100000_SCENARIO'
    value = None
    min_lot = None
    contract = {}
    lot_step = None
    profit_tick_factor = 1.0
    if quote == 'USD' and base not in ('XAU', 'XAG'):
        value = 1000 * move
    elif base == 'USD' and quote and candidate.stop > 0:
        value = 1000 * move / candidate.stop
    elif symbol == 'NAS100':
        # Published IG US Tech 100 USD100-per-point contract; MT5 mapping unconfirmed.
        value = move
        source = 'IG_US_TECH_100_USD100_PER_POINT_SCENARIO'
    # Account-specific USD tick value per one lot, in normalized price units.
    try:
        specs = json.loads(os.getenv('V3_PAPER_USD_TICK_SPECS', '{}'))
        spec = specs.get(symbol) if isinstance(specs, dict) else None
        if spec is not None:
            size, usd = spec['tick_size'], spec['usd_loss_per_tick_one_lot']
            if not all(type(x) in (int,float) and math.isfinite(x) and x > 0 for x in (size,usd)):
                raise ValueError()
            profit_usd = spec.get('usd_profit_per_tick_one_lot', usd)
            if not (type(profit_usd) in (int,float) and math.isfinite(profit_usd) and profit_usd > 0):
                raise ValueError()
            profit_tick_factor = profit_usd / usd
            value = .01 * move / size * usd
            source = 'CONFIGURED_USD_TICK_SPEC'
            contract = {key:spec.get(key) for key in ('contract_size','tick_size','usd_loss_per_tick_one_lot',
                        'minimum_lot','lot_step','profit_currency','usd_profit_per_tick_one_lot')}
            lot_step = spec.get('lot_step')
            if lot_step is not None and not (type(lot_step) in (int,float) and math.isfinite(lot_step) and lot_step>0):
                raise ValueError()
            minimum = spec.get('minimum_lot')
            if type(minimum) in (int,float) and math.isfinite(minimum) and minimum > 0:
                min_lot = minimum
    except (ValueError, KeyError, TypeError, AttributeError):
        return dict(lots=.01, stop_usd=None, source='INVALID_CONTRACT_SPEC')
    minimum_stop_usd = (min_lot * value / .01 if min_lot and value is not None else None)
    # Gross price-distance scenarios for the full 0.01 lot at each level separately.
    def target_usd(level):
        if value is None or not move or level is None or level <= 0:
            return None
        direction = 1 if candidate.side == 'BUY' else -1
        outcome = value * profit_tick_factor * direction * (level - risk['entry_reference']) / move
        if source == 'STANDARD_FX_100000_SCENARIO' and base == 'USD':
            outcome *= candidate.stop / level
        return outcome if math.isfinite(outcome) else None

    def rounded(amount):
        return round(amount, 2) if amount is not None and math.isfinite(amount) else None

    tp1, tp2 = target_usd(candidate.target), target_usd(candidate.target2)
    split = candidate.target2 is not None
    both_targets = (tp1 + tp2) / 2 if split and tp1 is not None and tp2 is not None else None
    planned_reward = both_targets if split else tp1
    gross_rr = planned_reward / value if planned_reward is not None and value and math.isfinite(value) else None

    return dict(lots=.01, contract=contract, costs_verified=False,
                lot_eligible=(.01 >= min_lot and math.isclose((.01-min_lot)/lot_step,round((.01-min_lot)/lot_step),abs_tol=1e-8)) if min_lot and lot_step else None,
                gross_tp1_usd=rounded(tp1), gross_tp2_usd=rounded(tp2),
                scaled_tp1_usd=rounded(tp1 / 2) if split and tp1 is not None else None,
                scaled_tp2_usd=rounded(tp2 / 2) if split and tp2 is not None else None,
                gross_planned_profit_usd=rounded(planned_reward), gross_planned_rr=rounded(gross_rr),
                minimum_stop_usd=minimum_stop_usd, stop_usd=rounded(value),
                source=source if value is not None else 'CONTRACT_OR_FX_RATE_REQUIRED')


def position_notes(db):
    rows = db.execute("""SELECT id,symbol,side,status,partial,net_r,mfe_r,mae_r
        FROM v3_paper_trades ORDER BY (status IN ('OPEN','TRACKING')) DESC,id DESC LIMIT 20""")
    lines = ['POZISYON TAKIBI VE KAPANIS DERSLERI']
    for tid,symbol,side,status,partial,result,mfe,mae in rows:
        if status == 'AMBIGUOUS':
            note = 'Cikis sirasi belirsiz. Ogrenme orneginden haric.'
        elif status == 'CLOSED':
            note = ('1R veya ustu kari geri verdi.' if result is not None and result < 0 and (mfe or 0) >= 1
                    else 'Kapanis kaydedildi.')
        elif partial:
            note = 'Kismi cikis yapildi. Kalan miktarin stopunu ve TP2 seviyesini izle.'
        elif (mfe or 0) >= 1:
            note = 'En az 1R lehe hareket goruldu. Ilk hedefe ve stopa kalan mesafeyi izle.'
        else:
            note = 'Bir sonraki kapanmis mumda ilk stop ve hedefi kontrol et.'
        lines.append(f'#{tid} {symbol} {side} {status} | {note} | sonuc={result}R MFE={mfe}R MAE={mae}R')
    return lines
