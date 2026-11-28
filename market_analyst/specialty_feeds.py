"""Bounded official RSS collection with source-specific persistent health."""
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC,datetime,timedelta
from hashlib import sha256
import json,logging,sqlite3
from pathlib import Path
from urllib.request import Request,urlopen
from urllib.parse import urlparse
from xml.etree import ElementTree
from .news_macro import SourceArticle,parse_feed,configured_news_feeds,DEFAULT_NEWS_FEEDS
from .calendar_sources import _retry_delay
LOG=logging.getLogger(__name__)

@dataclass(frozen=True)
class Feed:
    name:str
    url:str
    currencies:tuple=()
    groups:tuple=()
    symbols:tuple=()
    kind:str="macro"
    @property
    def key(self): return sha256(self.url.encode()).hexdigest()[:20]

BANK_CURRENCIES=(
 ("federalreserve.gov",("USD",)),("ecb.europa.eu",("EUR",)),
 ("bankofengland.co.uk",("GBP",)),("boj.or.jp",("JPY",)),
 ("bankofcanada.ca",("CAD",)),("rba.gov.au",("AUD",)),
 ("snb.ch",("CHF",)),("rbnz.govt.nz",("NZD",)),
 ("norges-bank.no",("NOK",)),("riksbank.se",("SEK",)),("hkma.gov.hk",("HKD",)),
)
EXTRA_FEEDS=(
 Feed("Hong Kong Monetary Authority","https://www.hkma.gov.hk/eng/other-information/rss/rss_press-release.xml",("HKD",)),
 Feed("Reserve Bank of New Zealand","https://www.rbnz.govt.nz/feeds/news",("NZD",)),
 Feed("Norges Bank Press Releases","https://www.norges-bank.no/en/rss-feeds/Press-releases---Norges-Bank/",("NOK",)),
 Feed("Sveriges Riksbank Press Releases","https://www.riksbank.se/en-gb/rss/press-releases/",("SEK",)),
 Feed("USGS Minerals","https://www.usgs.gov/news/minerals/feed",(),("metals",),(),"sector"),
 Feed("EIA Today in Energy","https://www.eia.gov/rss/todayinenergy.xml",(),("energy",),(),"sector"),
 Feed("NOAA Atlantic Weather","https://www.nhc.noaa.gov/index-at.xml",(),("energy",),(),"sector"),
 Feed("SEC Press Releases","https://www.sec.gov/news/pressreleases.rss",(),("indices",),
      ("NAS100","SPX500","US30"),"sector"),
)
def catalog():
    rows=[]
    for name,url in configured_news_feeds():
        host=(urlparse(url).hostname or "").lower()
        currencies=next((c for domain,c in BANK_CURRENCIES if host==domain or host.endswith("."+domain)),())
        sector=host=="eia.gov" or host.endswith(".eia.gov")
        rows.append(Feed(name,url,currencies,("energy",) if sector else (),(),"sector" if sector else "macro"))
    seen={f.url for f in rows}
    rows.extend(f for f in EXTRA_FEEDS if f.url not in seen)
    return tuple(rows)

def _parse_time(value):
    try:
        t=datetime.fromisoformat(value)
        return t.astimezone(UTC) if t.utcoffset() is not None else None
    except (ValueError,TypeError):return None

def _pack(article):
    return dict(headline=article.headline[:300],source=article.source,url=article.url,
                published_at=article.published_at.isoformat(),summary=article.summary[:1000])

def _unpack(row):
    return SourceArticle(row["headline"],row["source"],row["url"],
                         datetime.fromisoformat(row["published_at"]),row.get("summary",""))

@dataclass
class SpecialtyBatch:
    articles:tuple
    items:tuple
    health:dict
    feeds:dict
    at:datetime

def _fetch(feed,state,now,transport):
    stamp=_parse_time(state.get("validated_at"))
    cached=state.get("items",[])
    age=(now-stamp).total_seconds() if stamp else None
    current=age is not None and 0<=age<=600
    retry=_parse_time(state.get("retry_at"))
    if current and age<480:
        return dict(state,status="CACHE",available=True,feed_id=feed.key)
    if retry is not None and now<retry:
        return dict(state,status="BACKOFF_CACHE" if current else "BACKOFF",
                    available=current,feed_id=feed.key)
    try:
        request=Request(feed.url,headers={"User-Agent":"ForexAIAnalyst/3.0 (news research)"})
        with transport(request,timeout=8) as response:
            payload=response.read(2_000_001)
        if len(payload)>2_000_000:raise ValueError("RSS_TOO_LARGE")
        root=ElementTree.fromstring(payload)
        if root.tag.split("}")[-1] not in {"rss","feed","RDF"}:
            raise ValueError("RSS_DOCUMENT_REQUIRED")
        articles,failed=parse_feed(payload,feed.name)
        if failed and not articles:raise ValueError("RSS_ITEMS_UNPARSEABLE")
        items=[_pack(a) for a in articles if 0<=(now-a.published_at).total_seconds()<=172800][:40]
        return dict(validated_at=now.isoformat(),retry_at=None,items=items,
                    status="FETCHED",available=True,feed_id=feed.key,parse_failed=failed)
    except Exception as exc:
        delay=_retry_delay(exc,now)
        if getattr(exc,"code",None) in (403,404):delay=max(3600,delay)
        LOG.warning("V3_SPECIALTY_FEED_FAILED | feed=%s | error_type=%s | status=%s",
                    feed.name,type(exc).__name__,getattr(exc,"code",None))
        return dict(validated_at=state.get("validated_at"),retry_at=(now+timedelta(seconds=delay)).isoformat(),
            items=cached,status="FAILURE_CACHE" if current else "UNAVAILABLE",
            available=current,feed_id=feed.key,error_type=type(exc).__name__,
            http_status=getattr(exc,"code",None))

def collect(now,path,*,feeds=None,transport=None):
    feeds=tuple(feeds or catalog())
    transport=transport or urlopen
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    saved={}
    try:
        with closing(sqlite3.connect(path,timeout=5)) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS v3_specialty_feed_cache(feed_id TEXT PRIMARY KEY,payload TEXT NOT NULL)")
            for k,v in db.execute("SELECT feed_id,payload FROM v3_specialty_feed_cache"):
                try:
                    data=json.loads(v)
                    if isinstance(data,dict) and isinstance(data.get("items",[]),list):saved[k]=data
                except (ValueError,TypeError):pass
    except sqlite3.Error as exc:
        LOG.warning('V3_SPECIALTY_CACHE_UNAVAILABLE | stage=READ | error_type=%s',type(exc).__name__)
    with ThreadPoolExecutor(max_workers=4) as pool:
        states=list(pool.map(lambda f:_fetch(f,saved.get(f.key,{}),now,transport),feeds))
    items=[];health={};by_key={f.key:f for f in feeds}
    try:
        with closing(sqlite3.connect(path,timeout=5)) as db,db:
            db.execute("CREATE TABLE IF NOT EXISTS v3_specialty_feed_cache(feed_id TEXT PRIMARY KEY,payload TEXT NOT NULL)")
            for feed,state in zip(feeds,states):
                db.execute("INSERT OR REPLACE INTO v3_specialty_feed_cache VALUES(?,?)",
                           (feed.key,json.dumps(state,allow_nan=False)))
    except sqlite3.Error as exc:
        LOG.warning('V3_SPECIALTY_CACHE_UNAVAILABLE | stage=WRITE | error_type=%s',type(exc).__name__)
    for feed,state in zip(feeds,states):
        health[feed.key]={k:v for k,v in state.items() if k!="items"}
        if not state["available"]:continue
        for raw in state.get("items",[]):
            try:
                article=_unpack(raw)
                if 0<=(now-article.published_at).total_seconds()<=86400:
                    items.append(dict(feed_id=feed.key,article=article))
            except (ValueError,TypeError,KeyError):continue
    distinct={item["article"].canonical_url:item["article"] for item in items}
    LOG.info("V3_SPECIALTY_FEEDS | available=%s | total=%s | articles=%s",
             sum(bool(s["available"]) for s in states),len(feeds),len(distinct))
    return SpecialtyBatch(tuple(distinct.values()),tuple(items),health,by_key,now)

def health_report(db):
    try: rows=db.execute("SELECT feed_id,payload FROM v3_specialty_feed_cache").fetchall()
    except sqlite3.Error:return ["Haber kaynagi kaydi henuz yok."]
    names={f.key:f.name for f in catalog()}
    return [f"{names.get(k,k)}: {json.loads(v).get('status')} | son dogrulama UTC={json.loads(v).get('validated_at')}" for k,v in rows]
