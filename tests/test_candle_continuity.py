from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from market_analyst.candle_continuity import daily, enabled, record
from market_analyst.candle_health import series_health
from market_analyst.models import Timeframe


def at(hour, minute, day=9):
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def health(*stamps, reason="CURRENT_CONTIGUOUS_COMPLETED_HISTORY"):
    return {"5m": {"available": True, "reason": reason,
                   "continuity_closed_stamps": [stamp.isoformat() for stamp in stamps]}}


def sample(path, now, data, market="OPEN", unavailable=None):
    record(path, [("GBP/SEK", market, data, {"source": "IG_EXISTING_BATCH"},
                   {"status": "PRIMARY_REPAIR_UNRESOLVED"}, now, unavailable)], now)


def test_unique_closed_slots_and_real_recovery(tmp_path, caplog):
    path = tmp_path / "paper.sqlite3"
    caplog.set_level("INFO")
    sample(path, at(7, 6), health(at(6, 55), reason="STRATEGY_STALE_5m"))
    sample(path, at(7, 7), health(at(6, 55), reason="STRATEGY_STALE_5m"))
    sample(path, at(7, 11), health(at(7, 5)))  # A later candle does not fill 07:00.
    summary = daily(path, "2026-12-09")["GBP/SEK"]["5m"]
    assert summary["tested_open"] == 2
    assert summary["missing_first_check"] == 1
    assert summary["unresolved"] == 1
    assert summary["continuity_pct"] == 50.0
    assert caplog.text.count('"state": "MISSING"') == 1
    assert "STRATEGY_STALE_5m" in caplog.text
    assert "PRIMARY_REPAIR_UNRESOLVED" in caplog.text
    sample(path, at(7, 12), health(at(7, 0), at(7, 5)))
    summary = daily(path, "2026-12-09")["GBP/SEK"]["5m"]
    assert summary["recovered"] == 1
    assert summary["unresolved"] == 0
    assert summary["continuity_pct"] == 50.0
    assert "since_first_miss_seconds=360" in caplog.text


def test_unknown_closed_and_unvalidated_slots_are_outside_denominator(tmp_path):
    path = tmp_path / "paper.sqlite3"
    sample(path, at(7, 6), health(at(7, 0)), "UNKNOWN")
    sample(path, at(7, 11), health(at(7, 5)), "CLOSED")
    sample(path, at(7, 16), {"5m": {"available": True, "reason": "STRATEGY_INVALID_OHLC"}})
    summary = daily(path, "2026-12-09")["GBP/SEK"]["5m"]
    assert summary["tested_open"] == 0
    assert summary["broker_closed"] == summary["market_unknown"] == summary["data_unverified"] == 1
    assert summary["continuity_pct"] is None


def test_sampling_grace_multi_timeframe_and_istanbul_date(tmp_path):
    path = tmp_path / "paper.sqlite3"
    sample(path, at(23, 15, 8), {**health(at(23, 5, 8)), "15m": {
        "continuity_closed_stamps": [at(23, 0, 8).isoformat()]}})
    sample(path, at(23, 16, 8), {**health(at(23, 10, 8)), "15m": {
        "continuity_closed_stamps": [at(23, 0, 8).isoformat()]}})
    summary = daily(path, "2026-12-09")["GBP/SEK"]
    assert summary["5m"]["tested_open"] == 2
    assert summary["15m"]["tested_open"] == 1
    assert summary["15m"]["present_first_check"] == 1
    assert daily(path, "2026-12-08") == {}


def test_quiet_and_unscanned_slots_are_not_invented(tmp_path):
    path = tmp_path / "paper.sqlite3"
    sample(path, at(22, 6, 8), health())  # 01:06 TSİ.
    sample(path, at(23, 1, 8), health())  # Last completed slot was quiet.
    sample(path, at(23, 21, 8), health(at(23, 15, 8)))
    sample(path, at(23, 51, 8), health(at(23, 45, 8)))
    sample(path, at(8, 21, 12), health())  # Saturday.
    assert daily(path, "2026-12-09")["GBP/SEK"]["5m"]["tested_open"] == 2
    assert daily(path, "2026-12-12") == {}


def test_feature_flag_defaults_off(monkeypatch):
    monkeypatch.delenv("PAPER_CANDLE_CONTINUITY_ENABLED", raising=False)
    assert not enabled()
    monkeypatch.setenv("PAPER_CANDLE_CONTINUITY_ENABLED", "true")
    assert enabled()


def test_candle_health_evidence_keeps_stale_failure_and_only_valid_timestamps():
    now = at(7, 21)
    stamps = [at(7, 0) - timedelta(minutes=5 * i) for i in reversed(range(32))]
    bars = [SimpleNamespace(timestamp=stamp, open=1, high=2, low=1, close=2) for stamp in stamps]
    series = SimpleNamespace(candles=bars, symbol="GBP/SEK", timeframe=Timeframe.M5, provider="IG")
    before = series_health(series, series.symbol, series.timeframe, now)
    observed = series_health(series, series.symbol, series.timeframe, now, collect_closed_stamps=True)
    assert observed.pop("continuity_closed_stamps") == [stamp.isoformat() for stamp in stamps[-24:]]
    assert observed == before
    assert observed["reason"] == "STRATEGY_STALE_5m"
    bars[-1].close = -1
    invalid = series_health(series, series.symbol, series.timeframe, now, collect_closed_stamps=True)
    assert "continuity_closed_stamps" not in invalid


def test_scan_integration_uses_asset_clock_and_reuses_verified_quote(tmp_path, monkeypatch):
    from market_analyst.scan_health import enrich, report

    monkeypatch.setenv("PAPER_CANDLE_CONTINUITY_ENABLED", "true")
    path = tmp_path / "paper.sqlite3"
    evaluated = at(7, 6)
    symbol = "GBP/SEK"
    provider = SimpleNamespace(
        analysis_split=SimpleNamespace(path=path),
        _paper_quote_cache=SimpleNamespace(quotes={symbol: {
            "received_at": at(7, 7).isoformat(), "market_status": "TRADEABLE"}}))
    valid = dict(valid=True, available=True, fresh=True)
    payload = {"assets": {symbol: {
        "health": {tf: valid for tf in ("5m", "15m", "1h")},
        "data_evaluated_at": evaluated.isoformat(),
        "candle_continuity_health": health(at(7, 0)),
    }}}
    result = enrich(payload, provider, at(7, 8))
    assert result["assets"][symbol]["data_ready"]
    assert result["candle_continuity"][symbol]["5m"]["present_first_check"] == 1
    assert "candle_continuity_health" not in result["assets"][symbol]
    assert any("5m mum sürekliliği" in line for line in report(result, at(7, 8)))


def test_market_status_survives_price_batch_failure_with_original_timestamp():
    from market_analyst.scan_health import _continuity_market

    symbol = "GBP/SEK"
    broker = dict(status="TRADEABLE", checked_at=at(7, 7).isoformat(), source="IG_EXISTING_BATCH")
    provider = SimpleNamespace(_paper_quote_cache=SimpleNamespace(quotes={}),
                               _scan_market_states={symbol: broker})
    assert _continuity_market(provider, symbol, {}, at(7, 6)) == ("OPEN", broker)
    assert _continuity_market(provider, symbol, {}, at(7, 10)) == ("UNKNOWN", {})
    closed = dict(status="CLOSED", checked_at=at(7, 8).isoformat(), source="IG_MARKET_DETAIL_V3")
    assert _continuity_market(provider, symbol, closed, at(7, 8)) == ("CLOSED", closed)
