"""Covered public calendar fallback with bounded caching and redacted diagnostics."""
from datetime import UTC, datetime, timedelta, time
import json
import logging
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
from .news_macro import FinancialModelingPrepCalendarSource, EconomicEvent
from .agents.runtime import CalendarBatch

LOG = logging.getLogger("market_analyst")
PUBLIC_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
_public_cache = None
_fmp_retry_at = None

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

def fetch_calendar_batch(start, end, *, now=None):
    global _public_cache, _fmp_retry_at
    now = now or datetime.now(UTC)
    source = FinancialModelingPrepCalendarSource()
    if source.api_key and (_fmp_retry_at is None or now >= _fmp_retry_at):
        events = source.fetch(start, end)
        if source.last_fetch_verified:
            LOG.info("CALENDAR_STATUS | source=FMP | verified=true | events=%s", len(events))
            return CalendarBatch(events, verified=True, start=start, end=end, fetched_at=now)
        _fmp_retry_at = now + timedelta(hours=1)
        LOG.warning("CALENDAR_FALLBACK | primary=FMP | reason=UNAVAILABLE | retry_seconds=3600")
    try:
        if _public_cache is not None and 0 <= (now-_public_cache[0]).total_seconds() < 300:
            fetched, payload = _public_cache
        else:
            with urlopen(Request(PUBLIC_URL, headers={"User-Agent": "ForexAIAnalyst/3.0"}), timeout=15) as response:
                payload = json.loads(response.read())
            fetched = now
        batch = parse_public_calendar(payload, start=start, end=end, now=now)
        _public_cache = fetched, payload
        # Do not relabel cached content as freshly fetched.
        batch.fetched_at = fetched
        LOG.info("CALENDAR_STATUS | source=PUBLIC_WEEKLY | verified=true | events=%s | cache_age_seconds=%s",
                 len(batch), (now-fetched).total_seconds())
        return batch
    except Exception as exc:
        LOG.warning("CALENDAR_STATUS | source=PUBLIC_WEEKLY | verified=false | error_type=%s | http_status=%s",
                    type(exc).__name__, getattr(exc, "code", None))
        return CalendarBatch((), verified=False, start=start, end=end, fetched_at=now)
