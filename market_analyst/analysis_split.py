"""Quota-verified Yahoo/TwelveData analysis routing; execution quotes remain IG."""
from contextlib import closing
from datetime import UTC,datetime,timedelta
import hashlib,json,logging,math,os,sqlite3
from pathlib import Path
from .models import Timeframe
from .market_data import MarketDataUnavailable,CandleSeries,MultiTimeframeData,evaluate_freshness
from .commodity_store import aggregate_complete_candles
from .forex_history import recent_valid

LOG=logging.getLogger(__name__)
PRIMARY=(Timeframe.M5,Timeframe.M15,Timeframe.H1)
HISTORY=4200
CANDIDATES=("EUR/USD","GBP/USD","USD/JPY","USD/CHF","USD/CAD","AUD/USD","NZD/USD",
    "EUR/JPY","GBP/JPY","AUD/JPY","CAD/JPY","CHF/JPY","EUR/GBP","EUR/AUD",
    "EUR/CAD","EUR/CHF","GBP/AUD","GBP/CAD","GBP/CHF","AUD/CAD","AUD/CHF",
    "AUD/NZD","NZD/CAD","CAD/CHF")

def enabled():
    return os.getenv("ANALYSIS_PROVIDER_SPLIT_ENABLED","false").lower()=="true"

def capacity(daily_budget,minute_limit,*,request_delay=10,scan_seconds=300):
    # 24 hourly audits + 16 bootstrap/retry units are reserved ahead of allocation.
    per_symbol=math.ceil(86400/max(300,scan_seconds))
    by_day=max(0,(daily_budget-40)//per_symbol)
    by_time=max(0,int(max(0,scan_seconds-90)/max(.1,request_delay)))
    return min(24,by_day,max(0,minute_limit-2),by_time)

def verified_plan(payload):
    if not isinstance(payload,dict) or payload.get("status")=="error":
        raise ValueError("USAGE_RESPONSE_INVALID")
    minute=payload.get("plan_limit");used=payload.get("current_usage")
    if type(minute) is not int or minute<=0 or type(used) is not int or used<0:
        raise ValueError("USAGE_LIMIT_UNVERIFIED")
    daily=payload.get("plan_daily_limit")
    consumed=payload.get("daily_usage")
    if daily is not None or consumed is not None:
        if type(daily) is not int or daily<=0 or type(consumed) is not int or consumed<0:
            raise ValueError("DAILY_LIMIT_UNVERIFIED")
    return dict(minute_limit=minute,minute_used=used,daily_limit=daily,daily_used=consumed or 0)

def state_path(parent):
    return Path(parent.twelve_data.cache_path).parent/"analysis_split.sqlite3"

class QuotaAnalysisSplit:
    def __init__(self,parent,*,clock=None):
        self.parent=parent;self.td=parent.twelve_data;self.yf=parent.yfinance
        self.clock=clock or (lambda:datetime.now(UTC))
        self.path=state_path(parent);self.path.parent.mkdir(parents=True,exist_ok=True)
        self.active_td=set();self.planned=();self.series={};self.reasons={}
        self.last_metadata={};self.yahoo_scan_units=0
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS split_state(key TEXT PRIMARY KEY,value TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS yahoo_units(bucket TEXT PRIMARY KEY,units INTEGER)")
        self.yf._split_request_guard=self.reserve_yahoo

    def _read(self,key):
        with closing(sqlite3.connect(self.path)) as db:
            row=db.execute("SELECT value FROM split_state WHERE key=?",(key,)).fetchone()
        return json.loads(row[0]) if row else None

    def _write(self,key,value):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("INSERT INTO split_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key,json.dumps(value,allow_nan=False)))

    def audit(self,now):
        if not self.td.api_key:return dict(status="MISSING_TWELVEDATA_KEY")
        fingerprint=hashlib.sha256(self.td.api_key.encode()).hexdigest()
        cached=self._read("account")
        age=(now-datetime.fromisoformat(cached["at"])).total_seconds() if cached else None
        if (cached and cached.get("key_hash")==fingerprint and 0<=age<3600
                and cached["at"][:10]==now.date().isoformat()):
            return cached["plan"]
        # One attempt/hour, persisted across restarts. Do not print payloads/URLs.
        slot=now.replace(minute=0,second=0,microsecond=0)
        if not self.td.budget.claim_interval("SPLIT_USAGE_AUDIT",3600,now=slot):
            return dict(status="ACCOUNT_AUDIT_BACKOFF")
        try:
            raw=self.td._get("api_usage",{"apikey":self.td.api_key})
            plan=verified_plan(raw)
            actual_day=plan["daily_limit"] or 10000
            daily=min(actual_day,int(os.getenv("TWELVEDATA_DAILY_LIMIT",str(actual_day))))
            operational=min(daily,int(os.getenv("TWELVEDATA_DAILY_BUDGET",str(int(daily*.85)))))
            self.td.budget.configure_verified_limits(daily,operational,plan["minute_limit"],
                remote_daily_used=plan["daily_used"]+int(plan["daily_limit"] is not None),
                remote_minute_used=plan["minute_used"]+1,now=self.clock())
            plan.update(status="VERIFIED",local_daily_limit=daily,local_operational_budget=operational)
            self._write("account",dict(at=self.clock().isoformat(),key_hash=fingerprint,plan=plan))
            LOG.info("V3_PROVIDER_QUOTA | %s",json.dumps(plan,allow_nan=False))
            return plan
        except Exception as exc:
            LOG.warning("V3_PROVIDER_QUOTA_UNAVAILABLE | error_type=%s",type(exc).__name__)
            return dict(status="ACCOUNT_AUDIT_FAILED")

    def _restore_limits(self,plan):
        if plan.get("status")=="VERIFIED":
            self.td.budget.daily_limit=plan["local_daily_limit"]
            self.td.budget.operational_budget=plan["local_operational_budget"]
            self.td.budget.minute_limit=plan["minute_limit"]

    def uses_ig(self,symbol):
        from .market_groups import group_for
        return (getattr(self.parent.ig,"configured",False) is True
                and group_for(symbol) in {"metals","energy","indices"})

    def warm_hourly_repairs(self,policies):
        """Spend the existing eight-call repair allowance before optional context reads."""
        cached=getattr(self.yf,"cached_candles",None)
        if not callable(cached):return
        from .market_groups import group_for
        from .forex_history import repair, complete_yahoo_hourly
        from .scarcity import enabled, repair_streaks
        prioritize = (enabled()
                      and os.getenv("V3_INSTRUMENT_STRATEGIES_ENABLED", "false").lower() == "true"
                      and os.getenv("V3_SHADOW_AGENTS_ENABLED", "true").lower() == "true"
                      and os.getenv("FINAL_AI_APPROVAL_ENABLED", "true").lower() != "true")
        symbols=sorted(s for s in policies if group_for(s)=="forex")
        if not symbols:return
        offset=(int(self.clock().timestamp())//300*8)%len(symbols)
        symbols=symbols[offset:]+symbols[:offset]
        # This queue runs before the analyst's per-symbol scan order. Rank
        # actual repair candidates here, before the shared IG cap can be spent.
        priority = repair_streaks(self.parent, self.clock()) if prioritize else {}
        local, verified = [], []
        def needing_repair():
            for symbol in symbols:
                if prioritize and symbol in self.active_td:
                    # Only symbols admitted after td_series and IG quote validation.
                    verified.append(symbol)
                    continue
                status=getattr(getattr(self.parent.ig,"_paper_quote_cache",None),"quotes",{}).get(symbol,{})
                if status.get("market_status") in {"CLOSED","EDITS_ONLY","ON_AUCTION","ON_AUCTION_NO_EDITS"}:
                    continue
                native=cached(symbol,Timeframe.H1,260,allow_stale=True)
                if not native or recent_valid(native,3600,self.clock()):continue
                if prioritize:
                    # Match the Yahoo reader's exact H1 recovery check without
                    # writing the cache or issuing requests during scheduling.
                    m5 = cached(symbol, Timeframe.M5, 260, allow_stale=True) or ()
                    _, recovered = complete_yahoo_hourly(symbol, native, m5, self.clock())
                    if recovered:
                        local.append(symbol)
                        continue
                yield symbol, tuple(native)
        candidates = needing_repair()
        if prioritize:
            candidates = list(candidates)
            if candidates:
                lead = max(candidates, key=lambda pair: priority.get(pair[0], 0))
                if lead[0] in priority:
                    candidates.remove(lead)
                    candidates.insert(0, lead)
            LOG.info("PAPER_FX_H1_QUEUE | first=%s | active_td_skipped=%s | complete_m5_skipped=%s",
                     ",".join(s for s, _ in candidates[:8]), ",".join(verified), ",".join(local))
        before=getattr(self.parent,"_forex_repairs_this_scan",0);ready=[]
        for symbol, native in candidates:
            _,ok=repair(self.parent,symbol,Timeframe.H1,native,260,now=self.clock())
            if ok:ready.append(symbol)
        LOG.info("V3_FX_H1_PREWARM | extra_downloads=0 | repair_budget_max=8 | repairs_used=%s | ready=%s",
                 getattr(self.parent,"_forex_repairs_this_scan",0)-before,",".join(ready))

    def recover_startup_m5(self, policies, quotes):
        """Use at most two bounded broker repairs for recently active, open products."""
        if getattr(self, "_startup_m5_checked", False) or not quotes:
            return
        self._startup_m5_checked = True
        now = self.clock()
        expected = datetime.fromtimestamp(int(now.timestamp()) // 300 * 300 - 300, UTC)
        ig = self.parent.ig
        repair = getattr(ig, "repair_intraday_gap", None)
        store = getattr(ig, "candle_store", None)
        if not callable(repair) or store is None:
            return
        attempts = 0
        for symbol in sorted(policies):
            quote = quotes.get(symbol, {})
            if not self.uses_ig(symbol) or quote.get("market_status") not in {"TRADEABLE", "DEAL_NO_EDIT"}:
                continue
            try:
                age = (now - datetime.fromisoformat(quote["received_at"])).total_seconds()
                if not 0 <= age <= 120:
                    continue
                last = store.latest(symbol, Timeframe.M5)
                if last is None or not 300 <= (expected-last.timestamp).total_seconds() <= 1800:
                    continue
                attempts += 1
                repaired = repair(symbol, missing_tail_only=True)
                latest = repaired[-1].timestamp if repaired else last.timestamp
                LOG.info("V3_STARTUP_M5_GAP | symbol=%s | source=IG | first_missing=%s | expected=%s | latest=%s | complete=%s",
                         symbol, (last.timestamp+timedelta(minutes=5)).isoformat(), expected.isoformat(),
                         latest.isoformat(), latest >= expected)
            except (ValueError, KeyError, TypeError, OSError) as exc:
                LOG.warning("V3_STARTUP_M5_REPAIR_FAILED | symbol=%s | reason=%s",symbol,type(exc).__name__)
            if attempts >= 2:
                break

    def prepare(self,policies):
        now=self.clock();self.active_td=set();self.series={};self.reasons={};self.yahoo_scan_units=0
        plan=self.audit(now);self._restore_limits(plan)
        count=0
        if plan.get("status")=="VERIFIED":
            budget=self.td.budget.snapshot(now=now)
            count=capacity(budget.operational_budget,plan["minute_limit"],
                           request_delay=self.td.request_delay,
                           scan_seconds=int(os.getenv("SCAN_INTERVAL_SEC","300")))
            # Leave enough credits for the rest of this UTC day, including audits.
            slots_left=math.ceil((86400-(now.hour*3600+now.minute*60+now.second))/300)
            count=min(count,max(0,(min(budget.operational_remaining,budget.remaining_today)-4)//max(1,slots_left)))
        self.planned=tuple(s for s in CANDIDATES if s in policies)[:count]
        from .paper_quotes import prepare_quotes, PaperQuoteCache
        prepare_quotes(self.parent,tuple(policies))
        # Status must be sampled even when every strategy waits (e.g. weekends).
        # One batch replaces per-symbol status requests and respects retry TTL.
        quotes=getattr(self.parent.ig,"_paper_quote_cache",None)
        if isinstance(quotes,PaperQuoteCache) and quotes.symbols:
            quotes.quote(quotes.symbols[0])
        self.recover_startup_m5(policies, getattr(quotes, "quotes", {}))
        for symbol in self.planned:
            try:
                status=getattr(quotes,"quotes",{}).get(symbol,{})
                if status.get("market_status") in {"CLOSED","EDITS_ONLY","ON_AUCTION","ON_AUCTION_NO_EDITS"}:
                    raise MarketDataUnavailable("IG_MARKET_CLOSED")
                rows=self.td_series(symbol,now)
                # Validate against an independently observed IG execution quote.
                from .paper_costs import capture_quote
                data=MultiTimeframeData(symbol,{tf:CandleSeries(symbol,tf,b,"twelvedata_split",now)
                                                for tf,b in rows.items()},now)
                observed=capture_quote(self.parent,data,now,allow_http=False,clock=self.clock)
                from .family_strategies import atr
                vol=atr(rows[Timeframe.M5])
                if (not observed.get("available") or observed.get("delay_status")!="REALTIME"
                        or observed.get("new_entry_allowed") is not True):
                    raise MarketDataUnavailable("IG_QUOTE_UNVERIFIED")
                distance=abs(observed["mid"]-rows[Timeframe.M5][-1].close)
                if distance>max(2*observed["spread"],.5*vol):
                    raise MarketDataUnavailable("TD_IG_PRICE_ALIGNMENT_FAILED")
                self.active_td.add(symbol);self.series[symbol]=rows
                self.reasons[symbol]=dict(status="VERIFIED",mid_distance_atr=distance/vol if vol else None,
                    quote_at=observed["quote_at"],candle_at=rows[Timeframe.M5][-1].timestamp.isoformat())
            except Exception as exc:
                # Only fixed safe reason codes are emitted; no HTTP exception text.
                code=str(exc) if isinstance(exc,MarketDataUnavailable) and str(exc) in {
                    "IG_QUOTE_UNVERIFIED","IG_MARKET_CLOSED","TD_IG_PRICE_ALIGNMENT_FAILED","TD_SPLIT_HISTORY_INSUFFICIENT",
                    "TD_SPLIT_HISTORY_STALE_OR_GAPPED","TD_SPLIT_REFRESH_BUDGET_WAIT"} else type(exc).__name__
                self.reasons[symbol]=dict(status="YAHOO_FALLBACK",reason=code)
        ig_symbols={s for s in policies if self.uses_ig(s)}
        self.yf._split_excluded_primary=set(self.active_td)|ig_symbols
        self.yf.prepare_scan(policies)
        # Reuse the same Yahoo budget guard; only exact real minute buckets
        # may replace a stalled five-minute endpoint. Never bless stale input.
        from .yahoo_minute_repair import repair_cached_sources
        repair_cached_sources(self.yf,tuple(set(policies)-self.active_td),
                              now=self.clock(),ig=self.parent.ig)
        self.warm_hourly_repairs(policies)
        report=dict(at=self.clock().isoformat(),mode="YAHOO_TWELVEDATA",total=len(policies),
            planned_twelvedata=list(self.planned),active_twelvedata=sorted(self.active_td),
            yahoo_symbols=sorted(set(policies)-self.active_td-ig_symbols),
            ig_symbols=sorted(ig_symbols),quota=plan,
            allocation_checks=self.reasons,
            forex_primary_timeframes_single_source=False,
            forex_history_repair_enabled=True,
            ig_role="CANDLES_AND_EXECUTION_QUOTES" if ig_symbols else "EXECUTION_QUOTES_ONLY",
            yahoo_limits=dict(symbol_units_per_minute=self.yahoo_minute_limit,
                              symbol_units_per_day=self.yahoo_daily_limit,
                              official_quota_known=False))
        self._write("report",report)
        LOG.info("V3_PROVIDER_SPLIT | %s",json.dumps(report,allow_nan=False))
        return report

    def td_series(self,symbol,now):
        boundary=datetime.fromtimestamp(int(now.timestamp())//300*300,tz=UTC)
        if self.td.budget.claim_interval("SPLIT_M5:"+symbol,300,now=boundary):
            bars=tuple(self.td.get_completed_candles(symbol,Timeframe.M5,HISTORY,force_refresh=True))
        else:
            bars=tuple(self.td.cached_candles(symbol,Timeframe.M5,HISTORY,allow_stale=True) or ())
            if not bars:raise MarketDataUnavailable("TD_SPLIT_REFRESH_BUDGET_WAIT")
        result={Timeframe.M5:bars}
        for tf in (Timeframe.M15,Timeframe.H1):
            result[tf]=tuple(aggregate_complete_candles(bars,Timeframe.M5,tf,now=self.clock()))
        if any(len(b)<32 for b in result.values()):
            raise MarketDataUnavailable("TD_SPLIT_HISTORY_INSUFFICIENT")
        if not all(recent_valid(b,{Timeframe.M5:300,Timeframe.M15:900,Timeframe.H1:3600}[tf],self.clock())
                   for tf,b in result.items()):
            raise MarketDataUnavailable("TD_SPLIT_HISTORY_STALE_OR_GAPPED")
        return result

    def get(self,symbol,timeframe,limit,**kwargs):
        if symbol in self.active_td and timeframe in PRIMARY:
            bars=self.series[symbol][timeframe][-limit:]
            self.parent._effective_sources[(symbol,timeframe)]="twelvedata_split"
        else:
            bars=tuple(self.yf.get_completed_candles(symbol,timeframe,limit,
                **{k:v for k,v in kwargs.items() if k=="minimum_refresh_seconds"}))
            repaired=False
            if timeframe in PRIMARY:
                from .forex_history import repair
                bars,repaired=repair(self.parent,symbol,timeframe,bars,limit,now=self.clock())
            self.parent._effective_sources[(symbol,timeframe)]=(
                "ig_forex_yfinance_backfill" if repaired else "yfinance")
            if repaired:
                LOG.info("V3_FX_SELECTED_HISTORY | symbol=%s | timeframe=%s | latest=%s | rows=%s | tail=IG | older_history=YAHOO",
                         symbol,timeframe.value,bars[-1].timestamp.isoformat(),len(bars))
        self.last_metadata[(symbol,timeframe)]=bars
        return bars

    def freshness(self,symbol,timeframe,limit,*,freshness_limit_seconds=None):
        if (self.parent._effective_sources.get((symbol,timeframe))=="ig_forex_yfinance_backfill"
                and self.last_metadata.get((symbol,timeframe))):
            bars=self.last_metadata[(symbol,timeframe)];now=self.clock()
            seconds={Timeframe.M5:300,Timeframe.M15:900,Timeframe.H1:3600}[timeframe]
            expected=datetime.fromtimestamp((int(now.timestamp())//seconds-1)*seconds,tz=UTC)
            result=evaluate_freshness(bars[-1].timestamp,expected,seconds,True,now=now,
                    candle_duration_seconds=seconds,require_expected_match=True).metadata()
            fresh=bool(result["data_fresh"]) and recent_valid(bars,seconds,now)
            return dict(result,data_fresh=fresh,authoritative_data_fresh=fresh,usable_for_analysis=fresh,
                        source="IG_FX_TAIL_WITH_DISCLOSED_YAHOO_HISTORY",history_backfill_source="YAHOO",
                        refresh_result="VERIFIED_IG_TAIL_REPAIR")
        if symbol not in self.active_td or timeframe not in PRIMARY:
            return self.yf.freshness_metadata(symbol,timeframe,limit,
                        freshness_limit_seconds=freshness_limit_seconds)
        bars=self.series[symbol][timeframe];now=self.clock()
        seconds={Timeframe.M5:300,Timeframe.M15:900,Timeframe.H1:3600}[timeframe]
        expected=datetime.fromtimestamp((int(now.timestamp())//seconds-1)*seconds,tz=UTC)
        data=evaluate_freshness(bars[-1].timestamp,expected,seconds,True,now=now,
                candle_duration_seconds=seconds,require_expected_match=True).metadata()
        return dict(data,authoritative_data_fresh=data["data_fresh"],usable_for_analysis=data["data_fresh"],
                    source="TWELVEDATA_SPLIT_COHERENT_M5_RESAMPLED")

    def refresh_m5(self,symbols,expected,*,limit=260):
        symbols=tuple(symbols)
        requested=set();updated=set();failed=set()
        ig_symbols=tuple(s for s in symbols if self.uses_ig(s))
        if ig_symbols:
            result=self.parent._refresh_legacy_m5(ig_symbols,expected,limit=limit)
            for key,target in (("requested",requested),("updated",updated),("failed",failed)):
                target.update(result[key])
        symbols=tuple(s for s in symbols if not self.uses_ig(s))
        td=[s for s in symbols if s in self.active_td]
        for symbol in td:
            requested.add(symbol)
            try:
                self.series[symbol]=self.td_series(symbol,self.clock())
                if self.series[symbol][Timeframe.M5][-1].timestamp>=expected:updated.add(symbol)
                else:failed.add(symbol)
            except Exception:failed.add(symbol)
        yahoo=self.yf.prepare_m5_refresh([s for s in symbols if s not in self.active_td],expected,limit=limit)
        for key,target in (("requested",requested),("updated",updated),("failed",failed)):
            target.update(yahoo[key])
        return dict(requested=tuple(sorted(requested)),updated=tuple(sorted(updated)),failed=tuple(sorted(failed)))

    @property
    def yahoo_minute_limit(self):return max(1,int(os.getenv("YFINANCE_LOCAL_SYMBOLS_PER_MINUTE","96")))
    @property
    def yahoo_daily_limit(self):return max(1,int(os.getenv("YFINANCE_LOCAL_SYMBOLS_PER_DAY","24000")))

    def reserve_yahoo(self,units):
        now=self.clock();day=now.date().isoformat();minute=now.strftime("%Y-%m-%dT%H:%M")
        maximum=max(1,int(os.getenv("YFINANCE_LOCAL_SYMBOLS_PER_SCAN","320")))
        with closing(sqlite3.connect(self.path,timeout=30)) as db,db:
            db.execute("BEGIN IMMEDIATE")
            counts={}
            for bucket in ("D:"+day,"M:"+minute):
                row=db.execute("SELECT units FROM yahoo_units WHERE bucket=?",(bucket,)).fetchone()
                counts[bucket]=int(row[0]) if row else 0
            if (counts["D:"+day]+units>self.yahoo_daily_limit
                    or counts["M:"+minute]+units>self.yahoo_minute_limit
                    or self.yahoo_scan_units+units>maximum):
                raise MarketDataUnavailable("YF_LOCAL_DOWNLOAD_BUDGET_EXHAUSTED")
            for bucket,value in counts.items():
                db.execute("INSERT INTO yahoo_units VALUES(?,?) ON CONFLICT(bucket) DO UPDATE SET units=excluded.units",
                           (bucket,value+units))
            db.execute("DELETE FROM yahoo_units WHERE substr(bucket,3,10)<?",(day,))
        self.yahoo_scan_units+=units

def report_lines(database_path):
    path=Path(database_path).parent/"analysis_split.sqlite3"
    lines=["ANALIZ SAGLAYICILARI | Yahoo + Twelve Data + IG"]
    if not path.exists():return lines+["Dagilim henuz dogrulanmadi."]
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        row=db.execute("SELECT value FROM split_state WHERE key='report'").fetchone()
    if not row:return lines+["Dagilim henuz dogrulanmadi."]
    data=json.loads(row[0]);q=data["quota"]
    lines.extend([f"Kontrol UTC: {data['at']}",
        f"Twelve Data: {len(data['active_twelvedata'])} | Yahoo: {len(data['yahoo_symbols'])} | IG: {len(data.get('ig_symbols',[]))}",
        "IG mum rotasi: "+(", ".join(data.get("ig_symbols",[])) or "Yok"),
        "TD urunleri: "+(", ".join(data["active_twelvedata"]) or "Yok"),
        f"Kota dogrulamasi: {q['status']} | dakika={q.get('minute_limit','?')} | gunluk ic butce={q.get('local_operational_budget','?')}",
        "TD M15/H1 tam M5 gruplarindan uretilir. Yahoo FX eksikse IG gercek mumlariyla, fiyat olcegi ve sureklilik dogrulanarak onarilir; eski gosterge gecmisi Yahoo olabilir.",
        "IG rotasi metaller, enerji ve endekslerde mevcut CHART/REST onbellegini once kullanir; rota sayisi guncel veri sayisi degildir.",
        "Yahoo'nun yayimlanmis kesin kotasi yok; yerel tavan ve 429 bekleme korumasi uygulanir.",
        "Emtia Yahoo verisi vadeli kontrat vekilidir; IG spot/CFD fiyatiyla ayni urun sayilmaz."])
    for symbol,check in data["allocation_checks"].items():
        lines.append(f"{symbol}: {check['status']} | {check.get('reason','IG uyumu dogrulandi')}")
    return lines

