"""Bounded recovery of a stale cached commodity EPIC, verified with real UTC bars."""
from datetime import timedelta
from math import isfinite
import logging,re,json
from collections import Counter
from urllib.parse import quote,urlencode
LOG=logging.getLogger("market_analyst.ig")

def recover_cached_market(provider,symbol,old,*,now,boundary,start,points,reference,last_candle_at=None):
    from .models import Timeframe
    from .ig_provider import IGMarket,_parse_prices,IGUnavailable,_is_historical_allowance_error
    if symbol not in {"XAU/USD","XAG/USD","WTI","BRENT","NATGAS"}:return ()
    attempts=getattr(provider,"_stale_market_checks",None)
    if attempts is None:provider._stale_market_checks={};attempts=provider._stale_market_checks
    previous=attempts.get(symbol)
    retry=getattr(provider,"_stale_market_retry_seconds",{}).get(symbol,1800)
    if previous is not None and (now-previous).total_seconds()<retry:return ()
    attempts[symbol]=now
    try:
        detail=provider._request("GET","/markets/"+quote(old.ig_epic,safe=""),version="3")
        snap=detail.get("snapshot") or {}
        state=str(snap.get("marketStatus") or "UNKNOWN").upper()
        retries=getattr(provider,"_stale_market_retry_seconds",None)
        if retries is None:provider._stale_market_retry_seconds={};retries=provider._stale_market_retry_seconds
        retries[symbol]=300 if state in {"OFFLINE","UNKNOWN","TRADEABLE"} else 1800
        LOG.warning("IG_CACHED_MARKET_HEALTH | symbol=%s | epic=%s | status=%s | streaming=%s | "
                    "delay_minutes=%s | update_utc=%s",
                    symbol,old.ig_epic,state,(detail.get("instrument") or {}).get("streamingPricesAvailable"),
                    snap.get("delayTime"),str(snap.get("updateTimeUTC","missing"))[:40])
        # A regular market closure is not an invitation to switch contracts.
        regular_pause=(last_candle_at is None or (now-last_candle_at).total_seconds()<5400)
        if state in {"CLOSED","EDITS_ONLY","ON_AUCTION","ON_AUCTION_NO_EDITS","CLOSINGS_ONLY"} and regular_pause:
            return ()
        aliases={"XAU/USD":"Gold","XAG/USD":"Silver","WTI":"US Crude",
                 "BRENT":"Brent","NATGAS":"Natural Gas"}
        response=provider._request("GET","/markets",version="1",params=dict(searchTerm=aliases[symbol]))
        candidates=[]
        catalog=response.get("markets",())
        LOG.warning("IG_MARKET_RECOVERY_CATALOG | symbol=%s | count=%s | states=%s | products=%s",
            symbol,len(catalog),dict(Counter(str(i.get("marketStatus")) for i in catalog if isinstance(i,dict))),
            json.dumps([{k:i.get(k) for k in ("epic","instrumentName","instrumentType","expiry","marketStatus","bid","offer")}
                for i in catalog[:12] if isinstance(i,dict)],ensure_ascii=True,separators=(",",":")))
        for item in catalog:
            if not isinstance(item,dict):continue
            epic=item.get("epic");name=str(item.get("instrumentName") or "")
            if not epic or epic==old.ig_epic or item.get("marketStatus")!="TRADEABLE":continue
            kind=str(item.get("instrumentType") or "").upper()
            spot_metal=(symbol in {"XAU/USD","XAG/USD"} and kind=="CURRENCIES"
                        and str(epic).startswith("CS.D.") and "spot" in name.casefold())
            if kind!="COMMODITIES" and not spot_metal:continue
            expiry=str(item.get("expiry") or "").upper()
            if expiry not in {"","-","DFB","UNDATED"}:continue
            lower=name.casefold()
            token={"XAU/USD":"gold","XAG/USD":"silver","BRENT":"brent","NATGAS":"natural gas"}.get(symbol)
            if token and not re.search(r"\b"+re.escape(token)+r"\b",lower):continue
            if symbol=="WTI" and not ("crude" in lower and "brent" not in lower):continue
            if any(word in lower for word in ("ratio","weekend","option","eur","gbp","yen","jpy","aud","cad","€","£")):continue
            if item.get("streamingPricesAvailable") is False:continue
            try:
                bid,ask=float(item["bid"]),float(item["offer"])
                if not all(isfinite(v) and v>0 for v in (bid,ask,reference)) or ask<bid:continue
                if abs((bid+ask)/2/reference-1)>.05:continue
            except (KeyError,TypeError,ValueError,ZeroDivisionError):continue
            candidates.append((int("spot" in lower)+int("$" in lower),item))
        LOG.warning("IG_MARKET_RECOVERY_CANDIDATES | symbol=%s | validated_products=%s | reference=%s",symbol,len(candidates),reference)
        for _,item in sorted(candidates,key=lambda pair:pair[0],reverse=True)[:2]:
            if not provider._historical_network_permitted(symbol,Timeframe.M5):break
            if not provider._bootstrap_network_permitted(points,gap_repair=True):break
            offset=getattr(provider,"_history_offset_minutes",None)
            shift=timedelta(minutes=offset if offset is not None else 0)
            params=dict(resolution="MINUTE_5",pageSize=points,pageNumber=1,
                **{"from":(start+shift).strftime("%Y-%m-%dT%H:%M:%S"),
                   "to":(now+shift).strftime("%Y-%m-%dT%H:%M:%S")})
            provider._metrics["historical_requests"]+=1
            provider._metrics["historical_points_requested"]+=points
            data=provider._request("GET","/prices/"+quote(item["epic"],safe="")+"?"+urlencode(params),version="3")
            raw=data.get("prices",())
            utc=[r for r in raw if isinstance(r,dict) and r.get("snapshotTimeUTC")] if isinstance(raw,(list,tuple)) else []
            candles=_parse_prices(utc,300,now)
            if not candles or candles[-1].timestamp<boundary:
                LOG.warning("IG_MARKET_RECOVERY_HISTORY_STALE | symbol=%s | epic=%s | latest_utc=%s | expected=%s",
                    symbol,item["epic"],candles[-1].timestamp.isoformat() if candles else "missing",boundary.isoformat())
                continue
            if any(abs(b.close/reference-1)>.05 for b in candles):continue
            market=IGMarket(symbol,str(item["instrumentName"]),str(item["epic"]),old.mt5_symbol)
            provider._write_discovery(market)
            provider._markets[symbol]=market
            cache=getattr(provider,"_paper_quote_cache",None)
            if cache is not None:cache.quotes={};cache.next_refresh=0
            thread=getattr(provider.stream,"_thread",None)
            if thread is not None and thread.is_alive():
                provider.stream.stop()
                provider.stream.start()
            LOG.warning("IG_CACHED_MARKET_RECOVERED | symbol=%s | old_epic=%s | epic=%s | "
                        "latest_utc=%s | completed=%s | verified_price_family=true",
                        symbol,old.ig_epic,market.ig_epic,candles[-1].timestamp.isoformat(),len(candles))
            return candles
    except IGUnavailable as exc:
        if _is_historical_allowance_error(exc.error_code):provider._open_historical_circuit()
        LOG.warning("IG_CACHED_MARKET_RECOVERY_FAILED | symbol=%s | error_type=%s",
                    symbol,type(exc).__name__)
    except (TypeError,ValueError,AttributeError,KeyError,OverflowError) as exc:
        LOG.warning("IG_CACHED_MARKET_RECOVERY_FAILED | symbol=%s | error_type=%s",
                    symbol,type(exc).__name__)
    return ()
