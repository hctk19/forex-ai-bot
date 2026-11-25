"""48 explicit, versioned instrument research profiles. Hypotheses, not fitted returns."""
from dataclasses import asdict,dataclass
from hashlib import sha256
import json
from .assets import PROFILES
from .market_groups import group_for

VERSION="instrument_v1"
PLAYBOOKS={
    "balanced":("trend_pullback","break_retest","range_reversal","countertrend_reclaim"),
    "trend":("trend_pullback","break_retest","countertrend_reclaim"),
    "selective":("trend_pullback","break_retest"),
    "metal":("range_reversal","trend_pullback","break_retest","countertrend_reclaim"),
    "energy":("break_retest","trend_pullback","countertrend_reclaim"),
    "gas":("break_retest","trend_pullback","range_reversal"),
    "index":("opening_range","trend_pullback","break_retest","countertrend_reclaim"),
}
CURRENCY_DRIVERS={
    "USD":("Federal Reserve","inflation","employment","treasury yields"),
    "EUR":("European Central Bank","euro area inflation","European growth"),
    "GBP":("Bank of England","UK inflation","UK labour"),
    "JPY":("Bank of Japan","intervention","Japanese yields"),
    "CHF":("Swiss National Bank","safe haven","Swiss inflation"),
    "CAD":("Bank of Canada","crude oil","Canadian employment"),
    "AUD":("Reserve Bank of Australia","China","industrial metals"),
    "NZD":("Reserve Bank of New Zealand","dairy","New Zealand inflation"),
    "NOK":("Norges Bank","Brent","Norwegian inflation"),
    "SEK":("Sveriges Riksbank","Swedish inflation","European manufacturing"),
}

@dataclass(frozen=True)
class InstrumentProfile:
    symbol:str
    group:str
    playbooks:tuple
    sessions:tuple
    stop_floor:float
    stop_ceiling:float
    stop_buffer:float
    breakout_lookback:int
    pullback_lookback:int
    minimum_efficiency:float
    maximum_reversal_efficiency:float
    minimum_body:float
    maximum_bar_atr:float
    maximum_extension_atr:float
    minimum_rr:float
    news_currencies:tuple
    news_topics:tuple
    rationale:str
    version:str=VERSION
    rules_revision:str="r2"

    @property
    def profile_id(self):
        return self.version+"_"+self.symbol.replace("/","")+"_"+self.rules_revision

    @property
    def fingerprint(self):
        return sha256(json.dumps(asdict(self),sort_keys=True).encode()).hexdigest()

# Per-symbol choices are explicit. Shared mechanics are intentionally reusable.
# symbol, sessions, playbook set, stop floor, breakout window, pullback window,
# H1 efficiency, reversal ceiling, body ratio, rationale
FX_ROWS=(
 ("EUR/USD","LN","balanced",.9,12,5,.22,.38,.40,"Liquid overlap; reclaim and pullback are separate entries."),
 ("GBP/USD","LN","trend",1.1,14,5,.25,.32,.45,"Sterling expansion; wider stop and stronger body."),
 ("USD/JPY","TLN","trend",1.0,12,4,.24,.30,.45,"Tokyo and US rates; intervention headlines veto fresh entries."),
 ("USD/CHF","LN","balanced",1.0,16,5,.22,.32,.42,"Defensive CHF; reversal needs a confirmed zone reclaim."),
 ("USD/CAD","LN","balanced",1.0,14,5,.23,.34,.42,"CAD has a separate crude-oil news channel."),
 ("AUD/USD","SLN","balanced",.9,12,6,.22,.36,.40,"Sydney activity and China-sensitive commodity cycle."),
 ("NZD/USD","SLN","balanced",1.0,16,6,.24,.32,.43,"New Zealand liquidity; patient multi-bar pullback."),
 ("EUR/JPY","TLN","trend",1.1,14,5,.25,.30,.45,"Yen cross; require structure recovery for a reversal."),
 ("GBP/JPY","TLN","trend",1.3,18,4,.28,.25,.50,"Large yen-cross swings; stricter reversal and stop floor."),
 ("AUD/JPY","TSLN","balanced",1.1,14,5,.24,.30,.45,"Tokyo risk appetite and Australian macro."),
 ("NZD/JPY","TSLN","trend",1.2,18,6,.26,.27,.47,"Less liquid yen cross; longer confirmation window."),
 ("CAD/JPY","TLN","trend",1.2,16,5,.25,.28,.46,"Oil versus yen risk-off; both drivers are routed."),
 ("CHF/JPY","TL","selective",1.3,20,5,.28,.24,.50,"Two defensive currencies; directional setups only."),
 ("EUR/GBP","L","balanced",.9,18,7,.20,.40,.38,"European range behaviour; smaller body but real zone evidence."),
 ("EUR/AUD","SL","balanced",1.1,18,6,.24,.32,.43,"Europe versus China/Australia; wider structural stop."),
 ("EUR/CAD","LN","balanced",1.1,16,6,.24,.32,.43,"ECB versus Canadian policy and oil."),
 ("EUR/CHF","L","balanced",1.0,20,7,.20,.35,.40,"Slow European defensive cross; range confirmation."),
 ("EUR/NZD","SL","trend",1.2,20,6,.26,.28,.47,"Wide-spread cross; restrained directional entries."),
 ("GBP/AUD","SL","trend",1.3,20,5,.27,.27,.48,"Sterling/Australia volatility needs stronger confirmation."),
 ("GBP/CAD","LN","trend",1.2,18,5,.26,.28,.47,"Sterling and oil-sensitive CAD combination."),
 ("GBP/CHF","L","trend",1.2,18,5,.26,.27,.48,"Sterling expansion versus defensive CHF."),
 ("GBP/NZD","SL","selective",1.4,22,6,.29,.24,.52,"Wide spread and jump risk; no countertrend fallback."),
 ("AUD/CAD","SLN","balanced",1.0,18,7,.22,.35,.40,"Commodity-currency relative value; oil/China news separated."),
 ("AUD/CHF","SL","balanced",1.1,18,6,.23,.32,.43,"Risk-on AUD versus defensive CHF."),
 ("AUD/NZD","S","balanced",1.0,22,8,.20,.40,.38,"Regional relative policy; range entries use confirmed pivots."),
 ("NZD/CAD","SLN","balanced",1.1,20,7,.23,.33,.43,"NZ policy versus Canadian oil cycle."),
 ("NZD/CHF","SL","trend",1.2,20,6,.25,.28,.46,"Thin defensive cross; conservative reclaim permission."),
 ("CAD/CHF","LN","balanced",1.1,18,6,.23,.32,.43,"Oil and safe-haven competition."),
 ("USD/NOK","LN","selective",1.4,24,6,.28,.22,.52,"Thin oil-linked Nordic pair; avoid dip catching."),
 ("USD/SEK","LN","selective",1.3,22,6,.27,.24,.50,"Nordic liquidity and US/Swedish policy divergence."),
 ("EUR/SEK","L","selective",1.3,24,7,.26,.24,.48,"European/Nordic hours only; patient structural retest."),
 ("EUR/NOK","L","selective",1.4,24,7,.28,.22,.50,"European oil-linked cross; no automatic reversal."),
 ("GBP/SEK","L","selective",1.5,26,6,.30,.20,.54,"Wide-spread cross; strongest expansion guard."),
)
SESSION_NAMES={"T":"Tokyo","S":"Sydney","L":"London","N":"New York"}
def _fx(row):
    symbol,sessions,mode,floor,window,pullback,eff,rev,body,reason=row
    currencies=tuple(symbol.split("/"))
    topics=tuple(dict.fromkeys(t for c in currencies for t in CURRENCY_DRIVERS[c]))
    return InstrumentProfile(symbol,"forex",PLAYBOOKS[mode],
        tuple(SESSION_NAMES[s] for s in sessions),floor,3.0,.18,window,pullback,eff,rev,
        body,1.9,1.2,max(1.6,PROFILES[symbol].minimum_rr),currencies,topics,reason)

SPECIAL_ROWS=(
 # symbol, mode, sessions, floor, ceiling, buffer, breakout, pullback, efficiency,
 # reversal maximum efficiency, body, max bar ATR, max extension ATR, min RR, topics, rationale
 ("XAU/USD","metal",("London","New York"),1.2,3.2,.22,16,5,.22,.38,.40,2.0,1.1,1.7,
  ("gold","bullion","real yields","central bank gold","mining","Federal Reserve"),
  "Gold uses zone sweep/reclaim, real yields and central-bank bullion topics."),
 ("XAG/USD","metal",("London","New York"),1.5,3.5,.28,20,6,.25,.30,.45,1.9,1.0,1.8,
  ("silver","industrial demand","solar","mining","China","real yields"),
  "Silver has a wider stop, stricter reversal and industrial-demand routing."),
 ("WTI","energy",("London","New York"),1.4,3.6,.28,18,5,.26,.30,.45,1.9,1.1,1.8,
  ("crude","oil","EIA","inventories","refinery","Gulf of Mexico","hurricane"),
  "US crude uses inventory/refinery and Gulf supply evidence."),
 ("BRENT","energy",("London","New York"),1.4,3.6,.25,20,6,.25,.32,.44,1.9,1.1,1.8,
  ("brent","crude","OPEC","shipping","North Sea","supply","hurricane"),
  "Brent follows global supply, shipping and OPEC context."),
 ("NATGAS","gas",("London","New York"),1.8,4.0,.35,24,7,.30,.24,.50,1.6,.9,1.9,
  ("natural gas","LNG","storage","weather","heating","hurricane"),
  "Gas uses storage/weather topics and does not use a falling-market reclaim entry."),
 ("NAS100","index",("USCash",),1.2,3.2,.22,16,5,.24,.30,.45,1.8,1.0,1.6,
  ("technology","semiconductor","earnings","Nasdaq","artificial intelligence","Federal Reserve"),
  "Technology/rates; opening-range, intraday pullback and confirmed recovery."),
 ("SPX500","index",("USCash",),1.0,3.0,.20,18,6,.22,.35,.42,1.9,1.1,1.6,
  ("S&P","earnings","US equities","Federal Reserve","credit","growth"),
  "Broad US equities; sector-wide growth and credit context."),
 ("US30","index",("USCash",),1.3,3.4,.25,20,5,.25,.28,.46,1.8,1.0,1.6,
  ("Dow","industrial","manufacturing","earnings","trade","Federal Reserve"),
  "Industrial price-weighted index with wider structural swings."),
 ("GER40","index",("EUCash",),1.2,3.2,.22,16,5,.24,.30,.45,1.8,1.0,1.6,
  ("Germany","DAX","automotive","manufacturing","European Central Bank","energy"),
  "German export/manufacturing and European rates; local cash clock."),
 ("FRA40","index",("EUCash",),1.1,3.1,.22,18,6,.23,.32,.43,1.9,1.0,1.6,
  ("France","CAC","luxury","consumer","European Central Bank"),
  "French luxury/consumer exposure rather than a copied German entry profile."),
 ("EU50","index",("EUCash",),1.0,3.0,.20,20,6,.22,.34,.42,1.9,1.1,1.6,
  ("euro area","Euro Stoxx","banks","European Central Bank","credit"),
  "Pan-European banks and policy exposure; slower range confirmation."),
 ("UK100","index",("UKCash",),1.1,3.1,.22,20,7,.22,.34,.42,1.9,1.0,1.6,
  ("UK","FTSE","sterling","oil","mining","Bank of England"),
  "Commodity-heavy UK index with sterling and oil topics."),
 ("JPN225","index",("JapanCash",),1.3,3.4,.26,18,5,.25,.28,.46,1.8,1.0,1.6,
  ("Japan","Nikkei","yen","export","Bank of Japan","intervention"),
  "Japanese exporters and yen; Tokyo clock and lunch break."),
 ("HK50","index",("HKCash",),1.5,3.7,.30,22,5,.28,.25,.50,1.7,.9,1.7,
  ("Hong Kong","China","PBoC","property","Hang Seng","technology"),
  "China/Hong Kong headline sensitivity with strict extension guard."),
 ("AUS200","index",("AustraliaCash",),1.2,3.2,.24,20,6,.24,.30,.44,1.8,1.0,1.6,
  ("Australia","ASX","mining","iron ore","China","Reserve Bank of Australia"),
  "Australian miners/banks; Sydney DST and China demand."),
)
SPECIAL_CURRENCIES={"JPN225":("JPY","USD"),"HK50":("HKD","CNY","USD"),
 "AUS200":("AUD","USD"),"UK100":("GBP","USD"),"GER40":("EUR","USD"),
 "FRA40":("EUR","USD"),"EU50":("EUR","USD")}
def _special(row):
    symbol,mode,sessions,*values=row
    return InstrumentProfile(symbol,group_for(symbol),PLAYBOOKS[mode],sessions,
        *values[:11],SPECIAL_CURRENCIES.get(symbol,("USD",)),
        tuple(values[11]),values[12])

INSTRUMENT_PROFILES={r[0]:_fx(r) for r in FX_ROWS}
INSTRUMENT_PROFILES.update({r[0]:_special(r) for r in SPECIAL_ROWS})
if set(INSTRUMENT_PROFILES)!=set(PROFILES):
    raise RuntimeError("Instrument profile coverage must exactly match all 48 assets")

def get_profile(symbol):
    return INSTRUMENT_PROFILES[symbol]

def manifest():
    return [dict(asdict(p),profile_id=p.profile_id,fingerprint=p.fingerprint,
                 fitted=False,profitability_verified=False)
            for p in INSTRUMENT_PROFILES.values()]
