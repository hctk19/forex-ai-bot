"""Respect calendar throttling without inventing covered or fresh data."""
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
from urllib.error import HTTPError
from unittest.mock import Mock
import json
import pytest
import market_analyst.calendar_sources as cal
from market_analyst.agents.runtime import calendar_clearance

NOW=datetime(2026,11,24,16,0,tzinfo=UTC)

def payload():
    return [dict(title="US data",country="USD",date="2026-11-24T19:00:00+00:00",impact="High"),
            dict(title="Japan data",country="JPY",date="2026-11-25T01:00:00+00:00",impact="Medium")]

class Response:
    def __init__(self,data,etag='"week-1"'):
        self.data=data;self.headers={"ETag":etag}
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def read(self): return json.dumps(self.data).encode()

@pytest.fixture(autouse=True)
def clean(monkeypatch,tmp_path):
    for name in ("_public_cache","_public_etag","_public_retry_at","_fmp_retry_at"):
        monkeypatch.setattr(cal,name,None)
    monkeypatch.setenv("V2_STATE_DIR",str(tmp_path))
    monkeypatch.setattr(cal,"FinancialModelingPrepCalendarSource",lambda:NS(api_key=""))

def get(now=NOW):
    return cal.fetch_calendar_batch(now-timedelta(hours=1),now+timedelta(days=1),now=now)

def test_next_five_minute_scan_uses_cache_and_retains_real_validation_time(monkeypatch):
    fetch=Mock(return_value=Response(payload()));monkeypatch.setattr(cal,"urlopen",fetch)
    assert get().verified
    later=get(NOW+timedelta(seconds=300))
    assert later.verified and later.fetched_at==NOW
    assert fetch.call_count==1
    assert calendar_clearance(later,(),NOW+timedelta(seconds=350))==("verified_clear",False)

def test_restart_loads_covered_fresh_disk_cache_without_http(monkeypatch):
    monkeypatch.setattr(cal,"urlopen",Mock(return_value=Response(payload())))
    get()
    monkeypatch.setattr(cal,"_public_cache",None)
    fetch=Mock(side_effect=AssertionError("must use fresh persistent cache"))
    monkeypatch.setattr(cal,"urlopen",fetch)
    batch=get(NOW+timedelta(seconds=300))
    assert batch.verified and batch.fetched_at==NOW
    fetch.assert_not_called()

def test_429_uses_only_still_fresh_cache_and_honors_retry_after(monkeypatch):
    fetch=Mock(side_effect=[Response(payload()),
        HTTPError(cal.PUBLIC_URL,429,"limited",{"Retry-After":"900"},None)])
    monkeypatch.setattr(cal,"urlopen",fetch)
    get()
    batch=get(NOW+timedelta(seconds=500))
    assert batch.verified and batch.fetched_at==NOW
    # Covered interval with no selected events is still a valid empty calendar.
    assert len(batch)==2
    expired=get(NOW+timedelta(seconds=800))
    assert not expired.verified and fetch.call_count==2
    assert cal._public_retry_at==NOW+timedelta(seconds=1400)

def test_backoff_keeps_valid_empty_covered_calendar(monkeypatch):
    data=[dict(payload()[0],date="2026-11-27T19:00:00+00:00")]
    fetch=Mock(side_effect=[Response(data),HTTPError(cal.PUBLIC_URL,429,"limited",{},None)])
    monkeypatch.setattr(cal,"urlopen",fetch)
    first=get()
    assert first.verified and not first
    second=get(NOW+timedelta(seconds=500))
    assert second.verified and not second
    third=get(NOW+timedelta(seconds=550))
    assert third.verified and not third
    assert fetch.call_count==2

def test_304_provider_revalidation_updates_age_without_changing_event_data(monkeypatch):
    fetch=Mock(side_effect=[Response(payload()),HTTPError(cal.PUBLIC_URL,304,"unchanged",{},None)])
    monkeypatch.setattr(cal,"urlopen",fetch)
    original=get();now=NOW+timedelta(seconds=500)
    validated=get(now)
    assert validated.verified and validated.fetched_at==now
    assert [e.title for e in validated]==[e.title for e in original]
    request=fetch.call_args.args[0]
    assert request.get_header("If-none-match")=='"week-1"'

def test_expired_cache_is_never_relabelled_on_network_failure(monkeypatch):
    fetch=Mock(side_effect=[Response(payload()),TimeoutError("sensitive detail")])
    monkeypatch.setattr(cal,"urlopen",fetch)
    get()
    assert not get(NOW+timedelta(seconds=601)).verified

def test_invalid_new_week_response_does_not_overwrite_valid_cache(monkeypatch):
    bad=[dict(payload()[0],date="2026-11-17T19:00:00+00:00")]
    fetch=Mock(side_effect=[Response(payload()),Response(bad)])
    monkeypatch.setattr(cal,"urlopen",fetch)
    get()
    result=get(NOW+timedelta(seconds=500))
    assert result.verified and result.fetched_at==NOW
    assert cal._public_cache[1]==payload()

def test_cold_start_429_suppresses_repeated_network_calls(monkeypatch):
    fetch=Mock(side_effect=HTTPError(cal.PUBLIC_URL,429,"limited",{"Retry-After":"900"},None))
    monkeypatch.setattr(cal,"urlopen",fetch)
    assert not get().verified
    assert not get(NOW+timedelta(seconds=300)).verified
    assert fetch.call_count==1

def test_304_without_source_etag_does_not_verify_unknown_calendar(monkeypatch):
    monkeypatch.setattr(cal,"urlopen",Mock(side_effect=HTTPError(cal.PUBLIC_URL,304,"unchanged",{},None)))
    assert not get().verified

def test_retry_after_http_date_is_honored():
    exc=HTTPError(cal.PUBLIC_URL,429,"limited",{"Retry-After":"Tue, 24 Nov 2026 16:15:00 GMT"},None)
    assert cal._retry_delay(exc,NOW)==900

def test_failure_logging_does_not_expose_error_body(monkeypatch,caplog):
    monkeypatch.setattr(cal,"urlopen",Mock(side_effect=RuntimeError("SECRET_TEST_VALUE")))
    assert not get().verified
    assert "SECRET_TEST_VALUE" not in caplog.text
