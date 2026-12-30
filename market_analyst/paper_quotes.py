"""Read-only IG batch quote sampler; never subscribes extra streams or sends orders."""
from datetime import UTC, datetime, timedelta
from math import isfinite
import logging
import time
import re
import json
from urllib.parse import quote
from .ig_provider import IGMarketDataProvider, IGRateLimited
LOG = logging.getLogger("market_analyst.paper_quotes")

class PaperQuoteCache:
    TTL = 20.0
    def __init__(self, ig, symbols, *, monotonic=time.monotonic):
        self.ig = ig
        self.symbols = tuple(dict.fromkeys(symbols))[:50]
        self.clock = monotonic
        self.next_refresh = 0.0
        self.quotes = {}
        self.cursor = 0
        self.next_discovery = 0.0
        self.session_spec_day = None

    def quote(self, symbol):
        if self.clock() >= self.next_refresh:
            self.refresh()
        return self.quotes.get(symbol)

    def refresh(self):
        # Bound retries even on network/allowance failure. Never reuse old batch data.
        self.next_refresh = self.clock() + self.TTL
        self.quotes = {}
        markets = {}
        for symbol in self.symbols:
            market = self.ig._markets.get(symbol) or self.ig._read_discovery(symbol)
            if market is not None:
                markets[symbol] = market
        missing = [s for s in self.symbols if s not in markets]
        budget = min(8, len(missing)) if self.clock() >= self.next_discovery else 0
        if budget:
            self.next_discovery = self.clock() + 300
        ordered = missing[self.cursor % len(missing):] + missing[:self.cursor % len(missing)] if missing else []
        self.cursor += budget
        try:
            for symbol in ordered[:budget]:
                market = self.ig.discover_market(symbol)
                if market is not None:
                    markets[symbol] = market
            by_epic = {m.ig_epic: s for s,m in markets.items()}
            if not by_epic:
                return
            from .market_groups import group_for
            day=datetime.now(UTC).date().isoformat()
            full_specs=(self.session_spec_day!=day and any(group_for(s) in {'metals','energy','indices'} for s in by_epic.values()))
            payload = self.ig._request("GET", "/markets", version="2",
                params={"epics": ",".join(by_epic), "filter": "ALL" if full_specs else "SNAPSHOT_ONLY"})
            details = payload.get("marketDetails", ())
            if full_specs and details:
                self.session_spec_day=day
                specs=getattr(self.ig,'_broker_session_specs',None)
                if not isinstance(specs,dict):specs={};self.ig._broker_session_specs=specs
                for detail in details:
                    if not isinstance(detail,dict):continue
                    instrument=detail.get('instrument') or {}
                    symbol=by_epic.get(instrument.get('epic'))
                    if group_for(symbol) not in {'metals','energy','indices'}:continue
                    spec=dict(symbol=symbol,epic=instrument.get('epic'),at=datetime.now(UTC).isoformat(),
                        opening_hours=instrument.get('openingHours'),country=instrument.get('country'),
                        special_info=instrument.get('specialInfo'),calendar_verified=False)
                    specs[symbol]=spec
                    LOG.info('V3_BROKER_SESSION_SPEC | %s',json.dumps(spec,allow_nan=False)[:3000])
            first=next((d.get("snapshot") or {} for d in details if isinstance(d,dict)),{})
            LOG.info("V3_BATCH_TIME_SCHEMA | updateTime=%s | updateTimeUTC=%s | updateTimestampUTC=%s",
                     str(first.get("updateTime"))[:64],str(first.get("updateTimeUTC"))[:64],
                     str(first.get("updateTimestampUTC"))[:64])
            anchor = self.clock_anchor(details, by_epic)
            for detail in details:
                if not isinstance(detail, dict):
                    continue
                instrument = detail.get("instrument") or {}
                snap = detail.get("snapshot") or {}
                symbol = by_epic.get(instrument.get("epic"))
                if symbol is None:
                    continue
                delay = snap.get("delayTime")
                known = type(delay) in (int,float) and isfinite(delay) and delay >= 0
                self.quotes[symbol] = dict(
                    bid=snap.get("bid"),offer=snap.get("offer"),
                    epic=instrument.get("epic"),account_type=getattr(self.ig,"_account_type","UNKNOWN"),
                    environment=getattr(self.ig,"environment","UNKNOWN"),scaling_factor=snap.get("scalingFactor"),
                    timestamp=batch_timestamp(snap) or anchored_timestamp(snap,anchor),
                    delay_status=("DELAYED" if delay > 0 else "REALTIME") if known else "UNKNOWN",
                    delayed_price=(delay > 0) if known else None,
                    new_entry_allowed=(True if snap.get("marketStatus") in {"TRADEABLE","DEAL_NO_EDIT"} else
                        False if snap.get("marketStatus") in {"CLOSED","EDITS_ONLY","OFFLINE","SUSPENDED","ON_AUCTION","ON_AUCTION_NO_EDITS","CLOSINGS_ONLY"} else None),
                    provider="ig_market_batch",
                    timestamp_source="IG_BATCH_EPOCH_MS" if batch_timestamp(snap) else "IG_BATCH_CLOCK_ANCHORED_TO_V4_UTC",
                    timestamp_date_status="PROVIDER_EPOCH" if batch_timestamp(snap) else "DATE_INFERRED_FROM_V4_ANCHOR",
                    delay_source="IG_REST_SNAPSHOT_DELAY_TIME",
                    market_status=str(snap.get("marketStatus") or "UNKNOWN"),
                    received_at=datetime.now(UTC).isoformat())
            # Market availability is independent of quote freshness. Preserve
            # observed states through a later quote retry/backoff, with their
            # original receipt time; never retain prices for execution.
            states=getattr(self.ig,"_scan_market_states",None)
            if not isinstance(states,dict):
                states={};self.ig._scan_market_states=states
            for symbol,q in self.quotes.items():
                from .broker_h1_calendar import observe
                observe(symbol,q['epic'],q['market_status'],datetime.fromisoformat(q['received_at']))
                if q["market_status"] != "UNKNOWN":
                    states[symbol]=dict(status=q["market_status"],checked_at=q["received_at"],
                                        source="IG_EXISTING_BATCH",epic=q["epic"])
            nas=self.quotes.get("NAS100")
            if nas is not None:
                LOG.info("V3_NAS100_QUOTE | epic=%s | bid=%s | ask=%s | open=%s | delay=%s | scaling_factor=%s",
                    nas.get("epic"),nas.get("bid"),nas.get("offer"),nas.get("new_entry_allowed"),
                    nas.get("delay_status"),nas.get("scaling_factor"))
            LOG.info("V3_BATCH_QUOTES | requested=%s | returned=%s | discovery_remaining=%s | delay_known=%s | timestamp_valid=%s",
                len(by_epic),len(self.quotes),len(self.symbols)-len(markets),
                sum(q["delay_status"]!="UNKNOWN" for q in self.quotes.values()),
                sum(q["timestamp"] is not None for q in self.quotes.values()))
        except Exception as exc:
            # Exceptions can contain credential material: only log the class.
            self.quotes = {}
            if isinstance(exc, IGRateLimited):
                self.next_refresh = self.clock() + 300
            LOG.warning("V3_BATCH_QUOTES_FAILED | error_type=%s",type(exc).__name__)
        finally:
            self.next_refresh = max(self.next_refresh,self.clock()+self.TTL)

    def clock_anchor(self,details,by_epic):
        """Calibrate a time-only clock with the same market's v4 UTC epoch.
        No London/UTC assumption or receipt-time substitution. One extra GET.
        Other markets' dates are inferred from this anchor and disclosed.
        """
        # Ranking uses wall clocks only to choose which market to query.
        # A v4 timestamp is still mandatory; no receipt-time fallback.
        for detail in anchor_candidates(details,by_epic,datetime.now(UTC)):
            if not isinstance(detail,dict):
                continue
            epic=(detail.get("instrument") or {}).get("epic")
            snap=detail.get("snapshot") or {}
            if epic not in by_epic or clock_seconds(snap.get("updateTime")) is None:
                continue
            if snap.get("marketStatus")!="TRADEABLE":
                continue
            symbol=by_epic[epic]
            if "/" not in symbol or symbol.startswith(("XAU/","XAG/")):
                continue
            try:
                response=self.ig._request("GET","/markets/"+quote(epic,safe=""),version="4")
                anchor_snap=response.get("snapshot") or {}
                utc=anchor_snap.get("updateTimestampUTC")
                LOG.info("V3_BATCH_ANCHOR_SCHEMA | updateTimestampUTC=%s | updateTime=%s | updateTimeUTC=%s",
                         str(utc)[:64],str(anchor_snap.get("updateTime"))[:64],str(anchor_snap.get("updateTimeUTC"))[:64])
                if type(utc) not in (int,float) or not isfinite(utc):
                    return None
                stamp=datetime.fromtimestamp(utc/1000 if utc>10_000_000_000 else utc,UTC)
                age=(datetime.now(UTC)-stamp).total_seconds()
                if not 0 <= age <= 30:
                    LOG.info("V68_ANCHOR_REJECT | symbol=%s | age=%.3f",symbol,age)
                    return None
                seconds=clock_seconds(snap["updateTime"])
                utc_seconds=stamp.hour*3600+stamp.minute*60+stamp.second
                offset=(utc_seconds-seconds+43200)%86400-43200
                # Do not fit an arbitrary time shift to an old quote.
                rounded=round(offset/900)*900
                if rounded not in (0,-3600) or abs(offset-rounded)>5:
                    return None
                LOG.info("V3_BATCH_CLOCK_ANCHOR | symbol=%s | offset_seconds=%s | date_status=INFERRED_FROM_V4_UTC",symbol,rounded)
                return stamp,rounded
            except IGRateLimited:
                raise
            except Exception as exc:
                LOG.warning("V3_BATCH_ANCHOR_FAILED | error_type=%s",type(exc).__name__)
                return None
        return None

def anchor_candidates(details,by_epic,now):
    """Prioritize recent tradable FX clocks without changing eligibility."""
    current=now.hour*3600+now.minute*60+now.second
    majors=("EUR/USD","USD/JPY","GBP/USD","USD/CHF","AUD/USD","USD/CAD")
    ranked=[]
    for i,item in enumerate(details):
        if not isinstance(item,dict):
            continue
        snap=item.get("snapshot") or {}
        symbol=by_epic.get((item.get("instrument") or {}).get("epic"))
        seconds=clock_seconds(snap.get("updateTime"))
        if (not symbol or "/" not in symbol or symbol.startswith(("XAU/","XAG/"))
                or snap.get("marketStatus")!="TRADEABLE" or seconds is None):
            continue
        age=min((current-seconds-offset)%86400 for offset in (0,-3600))
        priority=majors.index(symbol) if symbol in majors else len(majors)
        ranked.append(((snap.get("delayTime")!=0,age,priority,i),item))
    return [item for _,item in sorted(ranked,key=lambda pair:pair[0])]


def clock_seconds(value):
    if not isinstance(value,str):
        return None
    match=re.search(r"(?:^|[ T])(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?$",value)
    if match is None:
        return None
    h,m,s=map(int,match.groups())
    return h*3600+m*60+s if h<24 and m<60 and s<60 else None

def anchored_timestamp(snap,anchor):
    seconds=clock_seconds(snap.get("updateTime"))
    if seconds is None or anchor is None:
        return None
    stamp,offset=anchor
    midnight=stamp.replace(hour=0,minute=0,second=0,microsecond=0)
    candidates=[midnight+timedelta(days=day,seconds=seconds+offset) for day in (-1,0,1)]
    return min(candidates,key=lambda t:abs((t-stamp).total_seconds()))

def batch_timestamp(snap):
    # Official /markets v2 updateTime is epoch milliseconds. Never reinterpret
    # an undocumented wall clock string, receipt time, or midnight as quote time.
    value = snap.get("updateTime")
    try:
        if isinstance(value,bool):
            return None
        epoch = float(value)
        if not isfinite(epoch) or epoch < 1_000_000_000_000:
            return None
        return datetime.fromtimestamp(epoch/1000,UTC)
    except (TypeError,ValueError,OverflowError,OSError):
        return None

def prepare_quotes(provider,symbols):
    ig = getattr(provider,"ig",None)
    if not isinstance(ig,IGMarketDataProvider) or not ig.configured:
        return
    cache = getattr(ig,"_paper_quote_cache",None)
    symbols = tuple(dict.fromkeys(symbols))[:50]
    if not isinstance(cache,PaperQuoteCache) or set(cache.symbols) != set(symbols):
        ig._paper_quote_cache = PaperQuoteCache(ig,symbols)


