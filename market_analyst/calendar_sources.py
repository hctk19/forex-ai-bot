"""Covered public calendar fallback with bounded caching and redacted diagnostics."""
from datetime import UTC, datetime, timedelta, time
import json
import logging
import os
from pathlib import Path
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from .news_macro import FinancialModelingPrepCalendarSource, EconomicEvent
from .agents.runtime import CalendarBatch

LOG = logging.getLogger("market_analyst")
PUBLIC_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
_public_cache = None
_fmp_retry_at = None
_public_retry_at = None
_public_etag = None
PUBLIC_REFRESH_SECONDS = 480
PUBLIC_MAX_AGE_SECONDS = 600

def parse_public_calendar(payload, *, start, end, now):
    if not isinstance(payload, list) or not payload:
        raise ValueError("EMPTY_OR_INVALID_PUBLIC_CALENDAR")
    events, dates = [], []
    for row in payload:
        if not isinstance(row, dict):
            raise ValueError("INVALID_CALENDAR_ROW")
        when = datetime.fromisoformat(str(row.get("date", "")))
        if when.utcoffset() is None:
            raise ValueError("TIMEZONE_REQUIRED")
        title, currency = str(row.get("title", "")).strip(), str(row.get("country", "")).upper()
        impact = str(row.get("impact", "")).lower()
        if impact == "holiday":
            impact = "low"
        if not title or (len(currency) != 3 or not currency.isalpha()) or impact not in {"low", "medium", "high"}:
            raise ValueError("INVALID_CALENDAR_FIELDS")
        dates.append(when)
        events.append(EconomicEvent(
            title=title, scheduled_at=when.astimezone(UTC), impact=impact,
            affected_assets=() if currency == "ALL" else (currency,),
            source="Forex Factory public weekly calendar", source_url=PUBLIC_URL,
            actual=None, forecast=str(row.get("forecast") or "") or None,
            previous=str(row.get("previous") or "") or None,
        ))
    zone = ZoneInfo("America/New_York")
    first = min(dates).astimezone(zone)
    sunday = first.date() - timedelta(days=(first.weekday()+1) % 7)
    covered_start = datetime.combine(sunday, time(), zone).astimezone(UTC)
    covered_end = datetime.combine(sunday+timedelta(days=7), time(), zone).astimezone(UTC)
    if not all(covered_start <= d.astimezone(UTC) < covered_end for d in dates):
        raise ValueError("MIXED_CALENDAR_WEEKS")
    if not (covered_start <= start <= now <= end <= covered_end):
        raise ValueError("CALENDAR_COVERAGE_MISSING")
    return CalendarBatch(
        tuple(e for e in events if start <= e.scheduled_at <= end),
        verified=True, start=start, end=end, fetched_at=now,
    )

def _cache_path():
    root=os.getenv("V2_STATE_DIR","").strip()
    return Path(root)/"public_calendar_cache.json" if root else None

def _load_public_cache(now):
    global _public_cache,_public_etag
    if _public_cache is not None:
        return
    path=_cache_path()
    if path is None:
        return
    try:
        if path.stat().st_size>2_000_000:
            return
        data=json.loads(path.read_text(encoding="utf-8"))
        fetched=datetime.fromisoformat(data["validated_at"])
        if (data.get("source_url")!=PUBLIC_URL or fetched.utcoffset() is None
                or not 0 <= (now-fetched).total_seconds() <= PUBLIC_MAX_AGE_SECONDS):
            return
        if not isinstance(data.get("payload"),list):
            return
        _public_cache=fetched,data["payload"]
        _public_etag=_safe_etag(data.get("etag"))
    except (OSError,ValueError,TypeError,KeyError):
        return

def _safe_etag(value):
    return value if isinstance(value,str) and 0<len(value)<=256 and "\r" not in value and "\n" not in value else None

def _save_public_cache(fetched,payload):
    path=_cache_path()
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True,exist_ok=True)
        data=dict(source_url=PUBLIC_URL,validated_at=fetched.isoformat(),
                  payload=payload,etag=_public_etag)
        temporary=path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(data,allow_nan=False),encoding="utf-8")
        os.replace(temporary,path)
    except (OSError,TypeError,ValueError):
        LOG.warning("CALENDAR_CACHE_WRITE_FAILED | action=KEEP_VALID_MEMORY_CACHE")

def _cached_batch(start,end,now,label):
    if _public_cache is None:
        return None
    fetched,payload=_public_cache
    age=(now-fetched).total_seconds()
    if not 0 <= age <= PUBLIC_MAX_AGE_SECONDS:
        return None
    try:
        batch=parse_public_calendar(payload,start=start,end=end,now=now)
    except (ValueError,TypeError,KeyError):
        return None
    batch.fetched_at=fetched
    LOG.info("CALENDAR_STATUS | source=%s | verified=true | events=%s | cache_age_seconds=%s",
             label,len(batch),age)
    return batch

def _retry_delay(exc,now):
    value=exc.headers.get("Retry-After") if getattr(exc,"headers",None) else None
    try:
        delay=float(value)
    except (ValueError,TypeError):
        try:
            when=parsedate_to_datetime(value)
            delay=(when-now).total_seconds()
        except (TypeError,ValueError,OverflowError):
            delay=300 if getattr(exc,"code",None)==429 else 60
    return max(60,min(86400,delay))

def fetch_calendar_batch(start, end, *, now=None):
    global _public_cache, _fmp_retry_at, _public_retry_at, _public_etag
    now=now or datetime.now(UTC)
    source=FinancialModelingPrepCalendarSource()
    if source.api_key and (_fmp_retry_at is None or now>=_fmp_retry_at):
        events=source.fetch(start,end)
        if source.last_fetch_verified:
            LOG.info("CALENDAR_STATUS | source=FMP | verified=true | events=%s",len(events))
            return CalendarBatch(events,verified=True,start=start,end=end,fetched_at=now)
        _fmp_retry_at=now+timedelta(hours=1)
        LOG.warning("CALENDAR_FALLBACK | primary=FMP | reason=UNAVAILABLE | retry_seconds=3600")
    _load_public_cache(now)
    cached=_cached_batch(start,end,now,"PUBLIC_WEEKLY_CACHE")
    age=(now-_public_cache[0]).total_seconds() if _public_cache else None
    if cached is not None and age<PUBLIC_REFRESH_SECONDS:
        return cached
    if _public_retry_at is not None and now<_public_retry_at:
        LOG.info("CALENDAR_REQUEST_BACKOFF | retry_seconds=%.1f",(_public_retry_at-now).total_seconds())
        return cached if cached is not None else CalendarBatch((),verified=False,start=start,end=end,fetched_at=now)
    try:
        headers={"User-Agent":"ForexAIAnalyst/3.0"}
        if _public_cache is not None and _public_etag:
            headers["If-None-Match"]=_public_etag
        try:
            with urlopen(Request(PUBLIC_URL,headers=headers),timeout=15) as response:
                payload=json.loads(response.read())
                etag=_safe_etag(response.headers.get("ETag")) if getattr(response,"headers",None) else None
            label="PUBLIC_WEEKLY"
        except HTTPError as exc:
            if exc.code!=304 or _public_cache is None or not _public_etag:
                raise
            # HTTP 304 is a provider revalidation, not a local receipt-time guess.
            payload=_public_cache[1]
            etag=_public_etag
            label="PUBLIC_WEEKLY_REVALIDATED"
        batch=parse_public_calendar(payload,start=start,end=end,now=now)
        _public_cache=now,payload
        _public_etag=etag
        _public_retry_at=None
        _save_public_cache(now,payload)
        LOG.info("CALENDAR_STATUS | source=%s | verified=true | events=%s | cache_age_seconds=0.0",
                 label,len(batch))
        return batch
    except Exception as exc:
        _public_retry_at=now+timedelta(seconds=_retry_delay(exc,now))
        LOG.warning("CALENDAR_FETCH_FAILED | error_type=%s | http_status=%s | retry_seconds=%s",
                    type(exc).__name__,getattr(exc,"code",None),(_public_retry_at-now).total_seconds())
        # Valid cached data keeps its original timestamp and coverage.
        if cached is not None:
            LOG.info("CALENDAR_FALLBACK_CACHE | age_seconds=%s",age)
            return cached
        LOG.warning("CALENDAR_STATUS | source=PUBLIC_WEEKLY | verified=false | reason=NO_FRESH_COVERED_CACHE")
        return CalendarBatch((),verified=False,start=start,end=end,fetched_at=now)
