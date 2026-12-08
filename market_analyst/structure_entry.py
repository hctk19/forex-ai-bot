"""Closed-candle family structure for a separately journaled PAPER experiment."""
from .models import Timeframe

PLAYBOOKS = {'forex':'trend_pullback', 'metals':'range_reversal',
             'energy':'break_retest', 'indices':'opening_range'}
PARAMETERS = dict(close_position=.65, touch_atr=.20, break_atr=.05,
                  maximum_sweep_atr=.75, breakout_bars=6, energy_range_bars=12,
                  metals_range_bars=12)


def pattern(profile, histories, side, vol, now):
    from .family_strategies import ema, efficiency, opening_range, opening_range_window, trend

    m5,m15,h1=(histories[tf] for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1))
    last,previous=m5[-1],m5[-2]
    model=PLAYBOOKS[profile.group]
    span=last.high-last.low
    location=((last.close-last.low) if side==1 else (last.high-last.close))
    move=side*(last.close-last.open)>0 and span>0 and location/span>=PARAMETERS['close_position']
    checks={'directional_close':move}
    info=dict(model=model,side='BUY' if side==1 else 'SELL',checks=checks)
    offset=PARAMETERS['touch_atr']*vol
    margin=PARAMETERS['break_atr']*vol

    if profile.group=='forex':
        # Use a confirmed M15 retracement level and a fresh M5 recovery.
        level=ema([bar.close for bar in m15],8)
        checks.update(h1_direction=trend(h1)==side,mtf_alignment=trend(m15)==side,
            retest=previous.low-offset<=level<=previous.high+offset,
            ema_reclaim=side*(previous.close-level)<=0 and side*(last.close-level)>margin,
            trigger_structure=side*(last.close-(previous.high if side==1 else previous.low))>0)
        info.update(pullback_ema=level,retest_candle_at=previous.timestamp.isoformat())
        return info

    if profile.group=='metals':
        # Freeze the range before the two reclaim candles.
        window=m15[-PARAMETERS['metals_range_bars']-1:-1]
        level=min(bar.low for bar in window) if side==1 else max(bar.high for bar in window)
        depth=side*(level-(previous.low if side==1 else previous.high))
        checks.update(confirmed_zone=side*(last.close-level)<=1.5*vol,
            liquidity_sweep=margin<depth<=PARAMETERS['maximum_sweep_atr']*vol,
            two_closed_reclaims=side*(previous.close-level)>0 and side*(last.close-level)>margin,
            trigger_structure=side*(last.close-previous.close)>margin,
            reversal_trend_ceiling=efficiency(h1)<=profile.maximum_reversal_efficiency,
            range_trend_not_opposing=trend(h1) in (0,side))
        info.update(zone=level,zone_source='FROZEN_M15_RANGE_EDGE')
        return info

    if profile.group=='indices':
        window=opening_range_window(profile.symbol,now)
        opening=opening_range(profile.symbol,m5,now) if window['active'] else None
        if opening is None:
            checks['opening_range_available']=False
            info.update(model_available=False,model_status=window['status'] if not window['active'] else 'OPENING_RANGE_CANDLES_MISSING')
            return info
        index_level=opening['high'] if side==1 else opening['low']
        info['opening_range']=opening

    # Energy: break a pre-break M5 range. Indices: break the exchange opening range.
    # In both, require a fresh touch, sustained hold, and a directional reclaim.
    checks.update(h1_direction=trend(h1)==side,mtf_alignment=trend(m15)==side,
                  breakout_close=False,retest=False,hold_level=False,trigger_structure=False)
    extreme=last.low if side==1 else last.high
    for back in range(1,PARAMETERS['breakout_bars']+1):
        i=len(m5)-1-back
        before=m5[i-PARAMETERS['energy_range_bars']:i]
        if profile.group=='indices':
            level=index_level
        else:
            level=max(bar.high for bar in before) if side==1 else min(bar.low for bar in before)
        broke=m5[i]
        if side*(m5[i-1].close-level)>0 or side*(broke.close-level)<=margin:
            continue
        held=all(side*(bar.close-level)>0 for bar in m5[i+1:])
        touched=abs(extreme-level)<=offset
        triggered=side*(last.close-level)>margin and side*(last.close-previous.close)>margin
        checks.update(breakout_close=True,retest=touched,hold_level=held,trigger_structure=triggered)
        info.update(breakout_level=level,breakout_candle_at=broke.timestamp.isoformat(),
                    retest_candle_at=last.timestamp.isoformat() if touched else None)
        if held and touched and triggered:
            break
    return info
