"""Frozen entry hypotheses for isolated forward PAPER experiments only."""
from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from .scarcity import RETEST

VERSION = "entrylab_v1"
STRUCTURE_POLICY = "v4_family_structure"
PARAMETERS = dict(rejection_wick_fraction=.35,close_position_min=.65,zone_atr_tolerance=.2)

@dataclass(frozen=True)
class EntryPolicy:
    candle_confirmation: bool = False
    early_trigger: bool = False
    neutral_m15: bool = False
    structural_stop: bool = False

POLICIES = {
    "pullback_followthrough": EntryPolicy(),
    "baseline": EntryPolicy(),
    STRUCTURE_POLICY: EntryPolicy(structural_stop=True),
    "v4_pullback_context": EntryPolicy(),
    "chase_retest": EntryPolicy(),
    RETEST: EntryPolicy(),
    "pullback_ema_reclaim_body": EntryPolicy(),
    "retest_efficiency_quality": EntryPolicy(),
    "candle_confirmation": EntryPolicy(candle_confirmation=True),
    "early_trigger": EntryPolicy(early_trigger=True),
    "neutral_m15": EntryPolicy(neutral_m15=True),
    "structural_stop": EntryPolicy(structural_stop=True),
    "combined": EntryPolicy(True, True, True, True),
}
LABELS = dict(confirmed_chase_retest="Teyitli kırılım sonrası kotasyonlu ilk geri test", v4_family_structure="Dort aile, dort fiyat yapisi",v4_pullback_context="V4 geri cekilme: H1 verimliligi yerine iki yonlu kapanis",chase_retest='Uzatma sonrasi bolge geri testi',pullback_ema_reclaim_body='Kucuk mumda EMA geri alimi',retest_efficiency_quality='Teyitli geri testte H1 verimliligi kalite notu',pullback_followthrough="Geri cekilmede iki kapanis teyidi",baseline="Mevcut kurallar",candle_confirmation="Fitil / mum teyidi",
              early_trigger="Erken tetikleyici",neutral_m15="Notr M15 toparlanmasi",
              structural_stop="Yapiya gore stop",combined="Dort degisiklik birlikte")

def experiment_evidence(policy):
    config = dict(asdict(POLICIES[policy]),parameters=dict(PARAMETERS))
    if policy in ("chase_retest", "pullback_ema_reclaim_body"):
        config["isolated_hypothesis_version"] = 1
    if policy == RETEST:
        from .scarcity import MAX_WAIT_BARS
        config["confirmed_retest"] = dict(max_wait_bars=MAX_WAIT_BARS, prior_baseline_chase_skip=True,
                                        first_retest_only=True, quote_after_close=True)
    if policy == STRUCTURE_POLICY:
        from .structure_entry import PARAMETERS as structure_parameters
        config["family_structure_revision"] = 1
        config["family_parameters"] = structure_parameters
    if policy == "v4_pullback_context":
        config["v4_pullback_context_revision"] = 1
    if policy == "retest_efficiency_quality":
        config["retest_efficiency_quality_version"] = 1
    if policy == "pullback_followthrough":
        config["two_close_pullback_version"] = 1
    raw = json.dumps(dict(version=VERSION,policy=policy,config=config),sort_keys=True)
    return dict(version=VERSION,policy=policy,config=config,
                fingerprint=sha256(raw.encode()).hexdigest(),paper_only=True)

def strategy_id(profile, setup, experiment=None):
    base = profile.profile_id+"_"+str(setup)
    if experiment is None:
        return base
    if not isinstance(experiment,dict):return None
    policy = experiment.get("policy")
    if policy not in POLICIES or experiment != experiment_evidence(policy):
        return None
    return base+"_"+VERSION+"_"+policy

def apply_pattern(pattern, name, profile, histories, side, vol, policy):
    if policy is None:
        return pattern
    rules = POLICIES[policy]
    from .models import Timeframe
    from .family_strategies import ema, trend
    m5,m15,h1 = (histories[tf] for tf in (Timeframe.M5,Timeframe.M15,Timeframe.H1))
    previous,last=m5[-2:]
    checks=pattern["checks"]
    proof=dict(original_checks=dict(checks),changes={})
    # Close position in the direction of the proposed trade: 1 is best.
    def close_position(bar):
        span=bar.high-bar.low
        return ((bar.close-bar.low) if side==1 else (bar.high-bar.close))/span if span>0 else 0.
    if (policy == "pullback_followthrough" and name == "trend_pullback"
            and [key for key, passed in checks.items() if not passed] == ["candle_body"]):
        # Two directional completed candles, each closing toward its own extreme.
        # All other baseline checks, including trigger, must already pass.
        confirmed = (side * (last.close - previous.close) > 0
                     and all(side * (b.close - b.open) > 0
                             and close_position(b) >= PARAMETERS["close_position_min"]
                             for b in (previous, last)))
        if confirmed:
            checks["candle_body"] = True
            proof["changes"]["candle_body"] = "TWO_DIRECTIONAL_PULLBACK_CLOSES"
    if rules.candle_confirmation and name in {"range_reversal","countertrend_reclaim"}:
        zone=pattern.get("zone")
        rejection=False
        if zone is not None and checks.get("two_closed_reclaims") is True:
            for bar in m5[-2:]:
                span=bar.high-bar.low
                wick=(min(bar.open,bar.close)-bar.low if side==1 else
                      bar.high-max(bar.open,bar.close))
                touched=bar.low<=zone+PARAMETERS["zone_atr_tolerance"]*vol and bar.high>=zone-PARAMETERS["zone_atr_tolerance"]*vol
                rejection |= (span>0 and touched and wick>=PARAMETERS["rejection_wick_fraction"]*span
                              and wick>=abs(bar.close-bar.open)
                              and close_position(bar)>=PARAMETERS["close_position_min"])
        proof["wick_rejection"]=rejection
        if not checks.get("candle_body") and rejection:
            checks["candle_body"]=True
            proof["changes"]["candle_body"]="ZONE_REJECTION_WITH_TWO_CLOSED_RECLAIMS"
    if rules.early_trigger and name in {"break_retest","opening_range","range_reversal","countertrend_reclaim"}:
        required=(("breakout_close","retest","hold_level") if name in {"break_retest","opening_range"}
                  else ("confirmed_zone","liquidity_sweep","two_closed_reclaims"))
        confirmation=(all(checks.get(k) is True for k in required)
                      and side*(last.close-previous.close)>0
                      and side*(last.close-last.open)>0 and close_position(last)>=PARAMETERS["close_position_min"])
        proof["early_close_confirmation"]=confirmation
        if not checks.get("trigger_structure") and confirmation:
            checks["trigger_structure"]=True
            proof["changes"]["trigger_structure"]="CONFIRMED_LEVEL_HOLD_AND_DIRECTIONAL_CLOSE"
    if rules.neutral_m15 and name in {"break_retest","opening_range"}:
        closes=[b.close for b in m15]
        fast=ema(closes,8)
        recovered=(trend(h1)==side and trend(m15)==0
                   and side*(closes[-1]-fast)>0
                   and side*(closes[-1]-closes[-2])>0
                   and side*(fast-ema(closes[:-1],8))>0)
        proof["neutral_m15_recovery"]=recovered
        if not checks.get("mtf_alignment") and recovered:
            checks["mtf_alignment"]=True
            proof["changes"]["mtf_alignment"]="NEUTRAL_M15_RECOVERY_WITH_ALIGNED_H1"
    if (policy=="retest_efficiency_quality" and name in ("break_retest","opening_range")
            and checks.get("h1_efficiency") is False
            and all(value for key,value in checks.items() if key!="h1_efficiency")):
        # Isolated test of redundant trend strength after every structural check passed.
        pattern["quality_warnings"]=["LOW_H1_EFFICIENCY"]
        del checks["h1_efficiency"]
        proof["changes"]["h1_efficiency"]="QUALITY_ONLY_AFTER_CONFIRMED_RETEST"
    if (policy == "pullback_ema_reclaim_body" and name == "trend_pullback"
            and [k for k,v in checks.items() if not v] == ["candle_body"]):
        level = pattern["pullback_ema"]
        if last.low <= level <= last.high and close_position(last) >= .75:
            checks["candle_body"] = True
            proof["changes"]["candle_body"] = "EMA_RECLAIM_CLOSE_IN_DIRECTIONAL_QUARTILE"
    if (policy == "v4_pullback_context" and name == "trend_pullback"
            and [k for k,v in checks.items() if not v] == ["h1_efficiency"]):
        # H1 direction and M15 alignment still have to pass. Replace only the
        # efficiency test, and only when the closed bars show renewed impulse.
        if (trend(h1)==trend(m15)==side and
                all(side*(b.close-b.open)>0 and close_position(b)>=.65 for b in (previous,last))
                and side*(last.close-previous.close)>.10*vol):
            del checks["h1_efficiency"]
            pattern["quality_warnings"]=["LOW_H1_EFFICIENCY"]
            proof["changes"]["h1_efficiency"]="TWO_DIRECTIONAL_CLOSES_WITH_ALIGNED_H1_M15"
    pattern["entry_policy_evidence"]=proof
    return pattern

def stop_anchor(pattern, profile, histories, side, vol, policy, fallback):
    if policy is None or not POLICIES[policy].structural_stop:
        return fallback,dict(source="LEGACY_LAST_FIVE_CANDLES")
    from .models import Timeframe
    bars=histories[Timeframe.M5]
    selected=None;source="LEGACY_LAST_FIVE_CANDLES"
    name=pattern["model"]
    if name in {"break_retest","opening_range"}:
        stamp=pattern.get("retest_candle_at")
        index=next((i for i,b in enumerate(bars) if b.timestamp.isoformat()==stamp),None)
        if index is not None:
            selected=bars[index:]
            source="CONFIRMED_RETEST_INVALIDATION"
    elif name=="trend_pullback":
        start=max(1,len(bars)-profile.pullback_lookback-1)
        pivots=[]
        for i in range(start,len(bars)-1):
            value=bars[i].low if side==1 else bars[i].high
            window=bars[i-1:i+2]
            if value==(min(b.low for b in window) if side==1 else max(b.high for b in window)):
                pivots.append(i)
        if pivots:
            selected=bars[pivots[-1]:]
            source="LATEST_CONFIRMED_PULLBACK_PIVOT"
    elif name in {"range_reversal","countertrend_reclaim"}:
        selected=bars[-5:]
        source="SWEEP_AND_RECLAIM_INVALIDATION"
    if not selected:
        return fallback,dict(source=source,fallback=True)
    levels=[b.low if side==1 else b.high for b in selected]
    level=pattern.get("breakout_level") if name in {"break_retest","opening_range"} else pattern.get("zone")
    if level is not None:levels.append(level)
    anchor=(min(levels) if side==1 else max(levels))-side*profile.stop_buffer*vol
    return anchor,dict(source=source,from_candle_at=selected[0].timestamp.isoformat(),
                       structural_level=anchor,legacy_level=fallback,
                       floor_atr=profile.stop_floor,ceiling_atr=profile.stop_ceiling)
