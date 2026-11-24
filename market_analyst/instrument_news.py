"""Per-instrument news routing and hazard evidence. Headlines are not price forecasts."""
from datetime import UTC,datetime,timedelta
from hashlib import sha256
import json,re
from .instrument_profiles import get_profile

RISK_WORDS=("emergency","unscheduled","intervention","trading halt","force majeure",
            "missile","attack","shutdown","hurricane warning","bank failure")
NEGATED_RISK=("no tropical cyclone","no active hurricane","no hurricane warning","no warnings")
def _auxiliary(profile,feed):
    if feed.kind!="sector" or "energy" not in feed.groups:return False
    return (profile.group=="forex" and bool({"CAD","NOK"}.intersection(profile.news_currencies))
            or profile.symbol in {"UK100","AUS200"})

def _feed_role(profile,feed):
    if feed.kind=="macro" and set(profile.news_currencies).intersection(feed.currencies):
        return "instrument_currency"
    if feed.kind=="macro" and not feed.currencies:
        return "global"
    if feed.kind=="sector":
        if feed.symbols and profile.symbol not in feed.symbols:return None
        if profile.group in feed.groups:return "group"
        if _auxiliary(profile,feed):return "instrument_driver"
    return None

def route(symbol,batch,now):
    p=get_profile(symbol)
    roles={k:_feed_role(p,f) for k,f in batch.feeds.items()}
    relevant=[k for k,r in roles.items() if r]
    def fresh(key):
        state=batch.health.get(key,{})
        try:
            stamp=datetime.fromisoformat(state["validated_at"])
            return (state.get("available") is True and stamp.utcoffset() is not None
                    and 0<=(now-stamp).total_seconds()<=600)
        except (KeyError,TypeError,ValueError):return False
    available=[k for k in relevant if fresh(k)]
    primary=[k for k in available if roles[k]!="global"]
    macro=[k for k in available if roles[k] in ("global","instrument_currency")]
    reports=[];seen=set();risk=[]
    for item in batch.items:
        key=item["feed_id"];role=roles.get(key)
        if not role or key not in available:continue
        article=item["article"]
        if article.published_at.utcoffset() is None:continue
        age=(now-article.published_at).total_seconds()
        if not 0<=age<=86400:continue
        text=(article.headline+" "+article.summary).casefold()
        # A sector feed's unrelated headlines do not acquire a symbol merely
        # because its group is available.
        topic_hits=[topic for topic in p.news_topics if topic.casefold() in text]
        if role in ("group","instrument_driver") and not topic_hits:continue
        identity=sha256(article.canonical_url.encode()).hexdigest()
        if identity in seen:continue
        seen.add(identity)
        currencies=set(batch.feeds[key].currencies).intersection(p.news_currencies)
        exposure={}
        if p.group=="forex":
            base,quote=symbol.split("/")
            exposure={c:"BASE" if c==base else "QUOTE" for c in currencies}
        else:exposure={c:"MACRO_EXPOSURE" for c in currencies}
        danger=[word for word in RISK_WORDS if word in text]
        if any(word in text for word in NEGATED_RISK):danger=[]
        if danger and age<=1800:risk.append(identity)
        reports.append(dict(id=identity,title=article.headline[:240],url=article.canonical_url,
            source=article.source,feed_id=key,role=role,published_at=article.published_at.isoformat(),
            age_seconds=age,topics=topic_hits,currency_exposure=exposure,
            risk_terms=danger if age<=1800 else [],
            directional_interpretation="UNINTERPRETED_NOT_A_PRICE_PREDICTION"))
    local_currencies=set(p.news_currencies)-({"USD"} if p.group=="indices" and p.symbol not in {"NAS100","SPX500","US30"} else set())
    covered_currencies=set(c for k in available for c in batch.feeds[k].currencies)
    local_ok=p.group!="indices" or bool(local_currencies.intersection(covered_currencies))
    verified=bool(primary) and local_ok and 0<=(now-batch.at).total_seconds()<=600
    result=dict(schema_version=1,symbol=symbol,profile_id=p.profile_id,
        profile_fingerprint=p.fingerprint,evaluated_at=now.isoformat(),verified=verified,
        state="RECENT_UNSCHEDULED_RISK" if risk else "RELEVANT_NEWS" if reports else
              "NO_RELEVANT_NEWS" if verified else "SOURCE_COVERAGE_UNAVAILABLE",
        valid_until=min([(datetime.fromisoformat(batch.health[k]["validated_at"])+timedelta(seconds=600)).isoformat() for k in primary],default=now.isoformat()),
        blocked=bool(risk),articles=sorted(reports,key=lambda r:(r["role"] not in ("group","instrument_driver"),r["age_seconds"]))[:12],
        source_coverage=dict(relevant=len(relevant),available=len(available),
            currencies_expected=list(p.news_currencies),currencies_available=sorted(set(p.news_currencies).intersection(covered_currencies)),
            missing_currency_sources=sorted(set(p.news_currencies)-covered_currencies),
            group_sources_available=sum(roles[k]=="group" for k in available),
            instrument_or_group_available=len(primary),macro_available=len(macro),
            unavailable=[batch.feeds[k].name for k in relevant if k not in available]),
        evaluated_count=len(reports),risk_article_ids=risk[:12],
        no_risk_override=True)
    result["digest"]=sha256(json.dumps(result,sort_keys=True,allow_nan=False).encode()).hexdigest()
    return result

def validate_context(context,symbol,now):
    if not isinstance(context,dict):return False,"INSTRUMENT_NEWS_CONTEXT_MISSING"
    p=get_profile(symbol)
    try:
        at=datetime.fromisoformat(context["evaluated_at"])
        if (context.get("schema_version")!=1 or context.get("symbol")!=symbol
            or context.get("profile_id")!=p.profile_id
            or context.get("profile_fingerprint")!=p.fingerprint or at.utcoffset() is None
            or not 0<=(now-at).total_seconds()<=600):
            return False,"INSTRUMENT_NEWS_CONTEXT_INVALID"
        data=dict(context);digest=data.pop("digest")
        expected=sha256(json.dumps(data,sort_keys=True,allow_nan=False).encode()).hexdigest()
        if digest!=expected:return False,"INSTRUMENT_NEWS_CONTEXT_CHANGED"
        valid_until=datetime.fromisoformat(context["valid_until"])
        if valid_until.utcoffset() is None or now>valid_until:return False,"INSTRUMENT_NEWS_SOURCE_STALE"
        if context.get("blocked") is True:return False,"INSTRUMENT_NEWS_SHOCK_WINDOW"
        if context.get("verified") is not True:return False,"INSTRUMENT_NEWS_SOURCE_UNAVAILABLE"
        return True,"INSTRUMENT_NEWS_CLEAR"
    except (KeyError,ValueError,TypeError,OverflowError):
        return False,"INSTRUMENT_NEWS_CONTEXT_INVALID"

def report(db):
    try:rows=db.execute("SELECT at,payload FROM v3_instrument_news ORDER BY at DESC LIMIT 48").fetchall()
    except Exception:return ["Enstruman haber kaydi henuz yok."]
    lines=["ENSTRUMANA OZEL HABER / KAYNAK KAPSAMI"]
    if rows:lines.append("Son kayit UTC: "+str(rows[0][0]))
    headlines={};references=[]
    for at,raw in rows:
        row=json.loads(raw);coverage=row["source_coverage"];refs=[]
        for item in row["articles"][:2]:
            key=item["id"]
            if key not in headlines and len(headlines)<8:
                headlines[key]=len(headlines)+1
                references.append(item)
            if key in headlines:refs.append(str(headlines[key]))
        missing=",".join(coverage.get("missing_currency_sources",[])) or "-"
        lines.append(f"{row['symbol']}: {row['state']} | haber={row['evaluated_count']} | kaynak={coverage['available']}/{coverage['relevant']} | eksik={missing} | ref={','.join(refs) or '-'}")
    lines.append("SECILEN BENZERSIZ BASLIKLAR (en fazla 8; tum kanit SQLite kaydindadir)")
    for item in references:
        url=item["url"]
        link=url if len(url)<=512 else "Uzun kaynak URL'si kalici haber kaydindadir."
        lines.append(f"[{headlines[item['id']]}] {item['title'][:120]} | {item['source'][:60]} | {link}")
    lines.append("Basliklar otomatik fiyat yonu ya da alim/satim yetkisi degildir.")
    return lines
