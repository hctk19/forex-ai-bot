"""Read-only IG batch quote sampler; never subscribes extra streams or sends orders."""
from datetime import UTC, datetime
from math import isfinite
import logging
import time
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
            payload = self.ig._request("GET", "/markets", version="2",
                params={"epics": ",".join(by_epic), "filter": "SNAPSHOT_ONLY"})
            for detail in payload.get("marketDetails", ()):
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
                    timestamp=batch_timestamp(snap),
                    delay_status=("DELAYED" if delay > 0 else "REALTIME") if known else "UNKNOWN",
                    delayed_price=(delay > 0) if known else None,
                    new_entry_allowed=(True if snap.get("marketStatus") == "TRADEABLE" else
                        False if snap.get("marketStatus") in {"CLOSED","EDITS_ONLY","OFFLINE","SUSPENDED","ON_AUCTION","ON_AUCTION_NO_EDITS"} else None),
                    provider="ig_market_batch",timestamp_source="IG_BATCH_EPOCH_MS",
                    delay_source="IG_REST_SNAPSHOT_DELAY_TIME",
                    received_at=datetime.now(UTC).isoformat())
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
    if not isinstance(cache,PaperQuoteCache) or cache.symbols != symbols:
        ig._paper_quote_cache = PaperQuoteCache(ig,symbols)
