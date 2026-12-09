"""Instrument-specific closed-candle planner. Every result is a PAPER hypothesis."""
from datetime import UTC,timedelta
from math import isfinite
from functools import lru_cache
from zoneinfo import ZoneInfo
from .family_strategies import (_validated,atr,ema,efficiency,trend,
    opposing_targets,opening_range,opening_range_window,weekly_pause,INDEX_CLOCKS)
from .instrument_profiles import get_profile,VERSION
from .market_groups import group_policy

@lru_cache(maxsize=256)
def _closed_trend_context(h1, m15):
    # Keys contain the complete closed bars so corrections invalidate cached values.
    return trend(h1),trend(m15),efficiency(h1)


SESSION_CLOCKS={
 "Tokyo":("Asia/Tokyo",9*60,16*60),
 "Sydney":("Australia/Sydney",8*60,17*60),
 "London":("Europe/London",8*60,16*60+30),
 "New York":("America/New_York",8*60,16*60),
}
def session_evidence(profile,now):
    if profile.group=="indices":
        zone,h,m=INDEX_CLOCKS[profile.symbol]
        local=now.astimezone(ZoneInfo(zone));minute=local.hour*60+local.minute
        close={"NAS100":960,"SPX500":960,"US30":960,"GER40":1050,"FRA40":1050,
               "EU50":1050,"UK100":990,"JPN225":930,"HK50":960,"AUS200":960}[profile.symbol]
        lunch=(profile.symbol=="JPN225" and 690<=minute<750 or
               profile.symbol=="HK50" and 720<=minute<780)
        active=local.weekday()<5 and h*60+m+30<=minute<close and not lunch
        return dict(active=active,sessions=[zone] if active else [],local_clock=local.isoformat())
    active=[]
    for name in profile.sessions:
        zone,start,end=SESSION_CLOCKS[name]
        local=now.astimezone(ZoneInfo(zone));minute=local.hour*60+local.minute
        if local.weekday()<5 and start<=minute<end:
            active.append(name)
    ny=now.astimezone(ZoneInfo("America/New_York"))
    rollover=16*60+45<=ny.hour*60+ny.minute<17*60+15
    return dict(active=bool(active) and not rollover,sessions=active,rollover=rollover)

def _failure(p,reason,evidence):
    return dict(symbol=p.symbol,group=p.group,strategy_id=p.profile_id,
                accepted=False,side="WAIT",reason=reason,evidence=evidence)

def _zone(histories,side,entry,vol):
    levels=[]
    from .models import Timeframe
    for tf in (Timeframe.M15,Timeframe.H1):
        bars=histories[tf][-64:]
        for i in range(2,len(bars)-2):
            window=bars[i-2:i+3]
            level=bars[i].low if side==1 else bars[i].high
            if level==(min(b.low for b in window) if side==1 else max(b.high for b in window)):
                if 0<=side*(entry-level)<=1.5*vol:
                    levels.append(level)
    return max(levels) if side==1 and levels else min(levels) if levels else None

def _decelerating(h1):
    changes=[abs(b.close-a.close) for a,b in zip(h1[-8:-1],h1[-7:])]
    before=sum(changes[:4])/4
    recent=sum(changes[-3:])/3
    return before>0 and recent<=.8*before

def _chase_retest_checks(bars, breakout_index, side, level, profile):
    preceding = bars[:breakout_index]
    breakout = bars[breakout_index]
    last = bars[-1]
    original_atr = atr(preceding) if len(preceding) >= 15 else 0
    stretched = original_atr > 0 and (
        abs(breakout.close-preceding[-1].close) > profile.maximum_extension_atr*original_atr
        or breakout.high-breakout.low > profile.maximum_bar_atr*original_atr)
    return dict(prior_no_chase=stretched and 1 <= len(bars)-1-breakout_index <= 6,
                fresh_exact_retest=last.low <= level <= last.high
                and all(side*(bar.close-level)>0 for bar in bars[breakout_index+1:]))


def _pattern(name,p,histories,side,vol,now,entry_policy=None):
    from .models import Timeframe
    m5,m15,h1=(histories[tf] for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1))
    last,previous=m5[-1],m5[-2]
    hdir,mdir,eff=_closed_trend_context(tuple(h1),tuple(m15))
    common=dict(candle_direction=side*(last.close-last.open)>0,
                candle_body=abs(last.close-last.open)/(last.high-last.low or 1)>=p.minimum_body)
    info=dict(model=name,side="BUY" if side==1 else "SELL",checks=common)
    if (entry_policy is None and name in ("trend_pullback","break_retest","opening_range")
            and not common["candle_body"] and hdir == mdir == side):
        # Two closed directional bars can confirm the same move in stages.
        span = max(last.high,previous.high) - min(last.low,previous.low)
        bodies = side * ((last.close-last.open) + (previous.close-previous.open))
        edge = last.high-last.close if side == 1 else last.close-last.low
        if (span > 0 and side*(previous.close-previous.open) > 0 and
                side*(last.close-last.open) > 0 and bodies >= p.minimum_body*span
                and edge <= .25*span and side*(last.close-previous.close) > 0
                and side*(last.close-(previous.high if side == 1 else previous.low)) > 0
                and abs(last.open-previous.close) <= .15*vol):
            del common["candle_body"]
            common["two_bar_follow_through"] = True
            info["entry_variant"] = "TWO_BAR_FOLLOW_THROUGH"
    if name=="trend_pullback":
        fast=ema([b.close for b in m5[:-1]],8)
        touched=False;opposite=False
        for i in range(max(1,len(m5)-1-p.pullback_lookback),len(m5)-1):
            level=ema([b.close for b in m5[:i+1]],8)
            touched|=m5[i].low<=level+.2*vol and m5[i].high>=level-.2*vol
            opposite|=side*(m5[i].close-m5[i].open)<0
        recovered=side*(last.close-fast)>.05*vol
        advance=side*(last.close-previous.close)>0
        structure=(last.low>=previous.low if side==1 else last.high<=previous.high)
        m15_recovered=mdir==side or (mdir==0 and side*(m15[-1].close-ema([b.close for b in m15],8))>0)
        common.update(h1_direction=hdir==side,mtf_alignment=m15_recovered,
            h1_efficiency=eff>=p.minimum_efficiency,pullback_touch=touched,
            pullback_opposite_candle=opposite,ema_reclaim=recovered,
            trigger_structure=advance and (side*(last.close-(previous.high if side==1 else previous.low))>0 or structure))
        # A completed inside bar can pause the trend without closing against it.
        mother = m5[-3]
        inside = previous.low >= mother.low and previous.high <= mother.high
        boundary = mother.high if side == 1 else mother.low
        if (entry_policy is None and not opposite and touched and inside
                and previous.high - previous.low < mother.high - mother.low
                and hdir == mdir == side and common.get("candle_body")
                and side * (last.close - boundary) > 0
                and side * (last.open - boundary) <= 0):
            del common["pullback_opposite_candle"]
            common["inside_bar_break_close"] = True
            info.update(entry_variant="INSIDE_BAR_BREAK", trigger_level=boundary)
        # A directional rejection can recover the EMA with a small body.
        # Require a strong close beyond the prior extreme, and a wick through the EMA.
        span = last.high - last.low
        wick = min(last.open,last.close)-last.low if side == 1 else last.high-max(last.open,last.close)
        edge = last.high-last.close if side == 1 else last.close-last.low
        rejects = (span > 0 and wick >= .45*span and edge <= .15*span and
                   last.low <= fast <= last.high and recovered and
                   side*(last.close-(previous.high if side == 1 else previous.low)) > 0)
        if entry_policy is None and common.get("candle_body") is False and rejects:
            del common["candle_body"]
            common["ema_wick_rejection_close"] = True
            info["entry_variant"] = "EMA_WICK_RECLAIM"
        info.update(pullback_ema=fast,pullback_lookback=p.pullback_lookback,
                    check_measurements=dict(
                        ema_reclaim=dict(value=side*(last.close-fast)/vol,operator=">",threshold=.05,unit="ATR"),
                        trigger_structure=dict(value=dict(advance=advance,structure_holds=structure,
                            signed_break=side*(last.close-(previous.high if side==1 else previous.low))),
                            operator="ADVANCE_AND_BREAK_OR_HOLD",threshold=True,unit="predicate")))
    elif name in ("break_retest","opening_range"):
        opening=opening_range(p.symbol,m5,now) if name=="opening_range" else None
        if name=="opening_range":
            window=opening_range_window(p.symbol,now)
            info["opening_range_window"]=window
            info["model_available"]=window["active"]
            info["model_status"]=window["status"]
            if opening is None:
                common["opening_range_data" if window["active"] else "opening_range_window"]=False
                if window["active"]:info["model_status"]="OPENING_RANGE_CANDLES_MISSING"
                return info
        candidates=[]
        # A real break may need several closed bars to retest. Never demand an
        # arbitrary exactly-three-bar choreography, or accept a failed hold.
        # A closed retest bar can also confirm beyond the preceding bar's extreme.
        # A closed opening-range retest may itself confirm the break.
        same_bar_retest = name == "break_retest" or entry_policy in (None, "chase_retest")
        latest_break = len(m5) - (2 if same_bar_retest else 3)
        for break_index in range(latest_break,max(p.breakout_lookback,len(m5)-p.pullback_lookback-3)-1,-1):
            old=m5[break_index-p.breakout_lookback:break_index]
            if len(old)<p.breakout_lookback:continue
            level=(opening["high"] if side==1 else opening["low"]) if opening else (
                max(b.high for b in old) if side==1 else min(b.low for b in old))
            broke=m5[break_index]
            breakout=(side*(broke.close-level)>0 and side*(m5[break_index-1].close-level)<=0)
            retests=[]
            retest_end = len(m5) if same_bar_retest else len(m5)-1
            for i in range(break_index+1,retest_end):
                b=m5[i]
                touched=(level-.6*vol<=b.low<=level+.2*vol if side==1 else
                         level-.2*vol<=b.high<=level+.6*vol)
                held=all(side*(x.close-level)>0 for x in m5[i:-1])
                if name == "opening_range" and i == len(m5)-1 and retests and entry_policy != "chase_retest":
                    continue
                if name == "opening_range" and i == len(m5)-1:
                    # Require the final bar to open on the broken side and
                    # actually touch the level before closing beyond the prior extreme.
                    touched = touched and side*(b.open-level) >= 0 and b.low <= level <= b.high
                if touched and held:retests.append(i)
            held=all(side*(b.close-level)>0 for b in m5[break_index+1:])
            pattern_checks=dict(breakout_close=breakout,retest=bool(retests),
                hold_level=held,
                trigger_structure=side*(last.close-(previous.high if side==1 else previous.low))>0)
            if entry_policy == "chase_retest":
                pattern_checks.update(_chase_retest_checks(m5, break_index, side, level, p))
                pattern_checks["fresh_exact_retest"] &= bool(retests) and retests[-1] == len(m5)-1
            candidates.append((sum(not v for v in pattern_checks.values()),pattern_checks,level,
                               break_index,retests[-1] if retests else None))
        if not candidates:
            common["breakout_history"]=False
            return info
        _,selected,level,bi,ri=min(candidates,key=lambda x:x[0])
        common.update(h1_direction=hdir==side,mtf_alignment=mdir==side,
            h1_efficiency=eff>=p.minimum_efficiency,**selected)
        info.update(breakout_level=level,breakout_candle_at=m5[bi].timestamp.isoformat(),
            retest_candle_at=m5[ri].timestamp.isoformat() if ri is not None else None,
            breakout_age_bars=len(m5)-1-bi)
        if opening:
            info["opening_range"]=opening
            if ri == len(m5)-1 and entry_policy is None:
                info["entry_variant"]="OPENING_RETEST_CLOSE"
    else:
        zone=_zone(histories,side,last.close,vol)
        swept=(min(b.low for b in m5[-5:-2])<zone-.05*vol if side==1 and zone is not None else
               max(b.high for b in m5[-5:-2])>zone+.05*vol if zone is not None else False)
        reclaimed=(zone is not None and side*(previous.close-zone)>0 and side*(last.close-zone)>0)
        trigger=side*(last.close-(previous.high if side==1 else previous.low))>0
        common.update(confirmed_zone=zone is not None,liquidity_sweep=swept,
            two_closed_reclaims=reclaimed,trigger_structure=trigger,
            reversal_trend_ceiling=eff<=p.maximum_reversal_efficiency)
        info.update(zone=zone,zone_source="CONFIRMED_M15_H1_PIVOT",two_closed_reclaims=reclaimed,
                    liquidity_sweep=swept,trigger_structure=trigger)
        if name=="countertrend_reclaim":
            slow=_decelerating(h1)
            common.update(opposing_h1_trend=hdir==-side,h1_deceleration=slow)
            info.update(countertrend=True,h1_deceleration=slow,actual_h1_trend=hdir)
        else:
            common["range_regime"]=eff<.25
            common["range_trend_not_opposing"]=hdir in (0,side)
            bounds=m15[-32:-1]
            lo,hi=min(b.low for b in bounds),max(b.high for b in bounds)
            position=(last.close-lo)/(hi-lo) if hi>lo else .5
            common["range_edge"]=position<=.3 if side==1 else position>=.7
            info.update(range_position=position,range_low=lo,range_high=hi)
    if entry_policy is not None:
        from .entry_policies import apply_pattern
        info=apply_pattern(info,name,p,histories,side,vol,entry_policy)
    return info

def propose(snapshot,*,now,entry_policy=None):
    from .models import Timeframe
    symbol=getattr(snapshot,"symbol",None)
    try:p=get_profile(symbol)
    except KeyError:
        return dict(symbol=symbol,group="unknown",strategy_id=VERSION,accepted=False,
                    side="WAIT",reason="INSTRUMENT_PROFILE_MISSING",evidence={})
    histories,error=_validated(snapshot,now)
    evidence=dict(profile_id=p.profile_id,profile_fingerprint=p.fingerprint,
        evaluated_at=now.isoformat(),profile_version=VERSION,setup="INSTRUMENT_MODELS",news_topics=list(p.news_topics),
        profile_rationale=p.rationale,rules_revision=p.rules_revision,profitability_verified=False,costs_verified=False)
    if entry_policy is not None:
        from .entry_policies import experiment_evidence
        evidence["entry_experiment"]=experiment_evidence(entry_policy)
    if error:return _failure(p,error,evidence)
    if entry_policy is None:
        bar = histories[Timeframe.M5][-1]
        evidence["watch_bar"] = (bar.timestamp.isoformat(), bar.close)
        evidence["watch_range"] = (bar.low, bar.high)
        evidence["watch_provider"] = getattr(snapshot.series[Timeframe.M5], "provider", None)
    if weekly_pause(now):return _failure(p,"STRATEGY_MARKET_WEEKEND",evidence)
    session=session_evidence(p,now)
    evidence["session"]=session
    session["quality_warning"] = None if session["active"] else "OUTSIDE_PROFILE_SESSION"
    if session.get("rollover"):return _failure(p,"ROLLOVER_WINDOW",evidence)
    m5,m15,h1=(histories[tf] for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1))
    vol=atr(m5);last=m5[-1]
    if not isfinite(vol) or vol<=0:return _failure(p,"STRATEGY_ZERO_VOLATILITY",evidence)
    bar_size=(last.high-last.low)/vol
    extension=abs(last.close-m5[-2].close)/vol
    base_checks=dict(bar_size=bar_size<=p.maximum_bar_atr,
                     extension=extension<=p.maximum_extension_atr)
    evidence.update(atr=vol,checks=base_checks,h1_efficiency=efficiency(h1),
        h1_trend=trend(h1),m15_trend=trend(m15),reference_candle_at=last.timestamp.isoformat(),
        body_ratio=abs(last.close-last.open)/(last.high-last.low or 1),
        extension_atr=extension)
    evidence["base_checks"]=base_checks
    evidence["check_measurements"]=dict(
        bar_size=dict(value=bar_size,operator="<=",threshold=p.maximum_bar_atr,unit="ATR"),
        extension=dict(value=extension,operator="<=",threshold=p.maximum_extension_atr,unit="ATR"))
    if not all(base_checks.values()):return _failure(p,"STRATEGY_EXPANSION_OR_CHASE",evidence)
    from .entry_policies import STRUCTURE_POLICY
    from .structure_entry import PLAYBOOKS, pattern as structure_pattern
    attempts=[]
    models=(PLAYBOOKS[p.group],) if entry_policy==STRUCTURE_POLICY else p.playbooks
    for model in models:
        if entry_policy == "chase_retest" and model not in ("break_retest","opening_range"):
            continue
        for side in (1,-1):
            if entry_policy==STRUCTURE_POLICY:
                pattern=structure_pattern(p,histories,side,vol,now)
            else:
                pattern=_pattern(model,p,histories,side,vol,now,**(dict(entry_policy=entry_policy) if entry_policy is not None else {}))
            passed=all(pattern["checks"].values())
            failed=[k for k,v in pattern["checks"].items() if not v]
            attempts.append(dict(model=model,side=pattern["side"],passed=passed,
                setup_confirmed=passed,failed=failed,checks=dict(pattern["checks"]),
                model_available=pattern.get("model_available",True),
                model_status=pattern.get("model_status","ACTIVE")))
            metrics=dict(pattern.get("check_measurements",{}))
            if entry_policy in (None,"baseline") and "candle_body" in pattern["checks"]:
                metrics["candle_body"]=dict(value=evidence["body_ratio"],operator=">=",threshold=p.minimum_body,unit="ratio")
            if "h1_efficiency" in pattern["checks"]:
                metrics["h1_efficiency"]=dict(value=evidence["h1_efficiency"],operator=">=",threshold=p.minimum_efficiency,unit="ratio")
            if "h1_direction" in pattern["checks"]:
                metrics["h1_direction"]=dict(value=evidence["h1_trend"],operator="==",threshold=side,unit="direction")
            attempts[-1]["check_measurements"]=metrics
            if not passed:continue
            structural=(min(b.low for b in m5[-5:])-p.stop_buffer*vol if side==1 else
                        max(b.high for b in m5[-5:])+p.stop_buffer*vol)
            stop_evidence={}
            if entry_policy is not None:
                from .entry_policies import stop_anchor
                structural,stop_evidence=stop_anchor(pattern,p,histories,side,vol,entry_policy,structural)
            distance=max(abs(last.close-structural),p.stop_floor*vol)
            if distance>p.stop_ceiling*vol:
                attempts[-1].update(passed=False,failed=["stop_ceiling"])
                attempts[-1]["checks"]["stop_ceiling"]=False
                metrics["stop_ceiling"]=dict(value=distance/vol,operator="<=",threshold=p.stop_ceiling,unit="ATR")
                continue
            stop=last.close-side*distance
            targets=opposing_targets(histories,side,last.close)
            if stop<=0 or not targets:
                attempts[-1].update(passed=False,failed=["target_structure"])
                attempts[-1]["checks"]["target_structure"]=False
                continue
            executable=last.close+side*.02*vol
            risk=abs(executable-stop)+.02*vol
            reward=side*(targets[0]-executable)-.02*vol
            rr=reward/risk
            minimum=max(p.minimum_rr,group_policy(symbol)["minimum_rr"])
            if rr<minimum:
                attempts[-1].update(passed=False,failed=["net_rr"])
                attempts[-1]["checks"]["net_rr"]=False
                attempts[-1].update(net_rr=rr,minimum_rr=minimum)
                metrics["net_rr"]=dict(value=rr,operator=">=",threshold=minimum,unit="R")
                continue
            target_source = "NEAREST_CONFIRMED_M15_H1_PIVOT_OR_EXTREME"
            structural_target = targets[0]
            structural_rr = rr
            # Take a first exit inside distant energy targets. Keep the original
            # opposing level for the runner and revalidate TP1 at the quote gate.
            first_exit_rr = max(2.0, minimum + 0.25)
            stage_energy = p.group == "energy" and model == "break_retest"
            stage_variant = pattern.get("entry_variant") in ("EMA_WICK_RECLAIM", "TWO_BAR_FOLLOW_THROUGH")
            if (stage_energy or stage_variant) and rr > 2 * first_exit_rr:
                first_exit = executable + side * (first_exit_rr * risk + .02 * vol)
                targets = [first_exit, structural_target]
                rr = first_exit_rr
                target_source = "ENERGY_BREAK_RETEST_STAGED_EXIT" if stage_energy else "CONFIRMED_ENTRY_STAGED_EXIT"
            ev=dict(evidence)
            ev.update(pattern)
            ev.update(setup=model,checks=dict(base_checks,**pattern["checks"]),
                attempts=attempts,net_rr=rr,minimum_rr=minimum,stop_atr=distance/vol,
                target_source=target_source,structural_target=structural_target,structural_rr=structural_rr,
                countertrend=model=="countertrend_reclaim")
            if entry_policy is not None:ev["stop_policy_evidence"]=stop_evidence
            score=min(85,66+int(evidence["body_ratio"]*10)+int(efficiency(h1)*8))
            mean_reversion=model in ("range_reversal","countertrend_reclaim")
            from .entry_policies import strategy_id
            return dict(symbol=symbol,group=p.group,strategy_id=strategy_id(p,model,ev.get("entry_experiment")) + {"EMA_WICK_RECLAIM":"_wick", "TWO_BAR_FOLLOW_THROUGH":"_two_bar", "INSIDE_BAR_BREAK":"_inside_break", "OPENING_RETEST_CLOSE":"_or_retest_close"}.get(ev.get("entry_variant"), ""),
                accepted=True,side=pattern["side"],reason=model,entry=last.close,stop=stop,
                target=targets[0],target2=targets[1] if len(targets)>1 else None,
                atr=vol,confidence=score,regime="mean_reversion" if mean_reversion else "strong_trend",
                trend="bullish" if trend(h1)==1 else "bearish" if trend(h1)==-1 else "neutral",evidence=ev)
    # Expired opening windows must not hide an active model or a confirmed
    # setup rejected by stop/target/RR validation. This ranking never admits a trade.
    best=min(attempts,key=lambda a:(not a["model_available"],
        not a["setup_confirmed"],len(a["failed"]))) if attempts else None
    evidence.update(attempts=attempts,closest_model=best["model"] if best else None,
                    closest_side=best["side"] if best else None,
                    closest_model_status=best["model_status"] if best else None,
                    failed_checks=list(best["failed"]) if best else [],
                    checks=dict(base_checks,**(best["checks"] if best else {})))
    return _failure(p,"INSTRUMENT_SETUPS_NOT_CONFIRMED",evidence)

