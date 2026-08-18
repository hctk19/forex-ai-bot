"""IG PRICE dealing semantics and CHART timestamp correctness regressions."""

from __future__ import annotations

import inspect
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.ig_provider import IGMarketDataProvider
from market_analyst.ig_streaming import (
    CHART_FIELDS, PRICE_FIELDS, IGChartM5CandleBuilder, IGStreamingManager,
    completed_m5_open_boundary, is_dlg_market_active,
    is_dlg_new_entry_allowed, normalize_dlg_flag,
)
from market_analyst.models import Candle, Timeframe


def _store(tmp_path: Path) -> CommodityCandleStore:
    return CommodityCandleStore(database_url="", sqlite_path=tmp_path / "candles.sqlite3")


def _manager(tmp_path: Path) -> IGStreamingManager:
    manager = IGStreamingManager(SimpleNamespace(configured=False), _store(tmp_path))
    manager._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    return manager


def _price_update(now: datetime, *, dlg_flag: object = "DEAL", delay: object = "0") -> dict[str, object]:
    return {
        "TIMESTAMP": str(int(now.timestamp() * 1000)),
        "BIDPRICE1": "2499", "ASKPRICE1": "2501",
        "DLG_FLAG": dlg_flag, "DELAY": delay,
    }


def _chart_update(raw_utm: datetime, *, completed: object = "1") -> dict[str, object]:
    return {
        "UTM": str(int(raw_utm.timestamp() * 1000)),
        "BID_OPEN": "99", "BID_HIGH": "103", "BID_LOW": "97", "BID_CLOSE": "101",
        "OFR_OPEN": "101", "OFR_HIGH": "105", "OFR_LOW": "99", "OFR_CLOSE": "103",
        "CONS_END": completed, "CONS_TICK_COUNT": "10",
    }


@pytest.mark.parametrize(
    "raw,normalized,active,new_entry",
    (
        ("DEAL", "DEAL", True, True),
        ("deal-no-edit", "DEALNOEDIT", True, True),
        ("SUSPEND", "SUSPEND", False, False),
        ("CLOSED", "CLOSED", False, False),
        ("CLOSINGSONLY", "CLOSINGSONLY", True, False),
        ("TRADEABLE", "UNKNOWN", False, False),
        ("AUCTIONNOEDIT", "AUCTIONNOEDIT", True, False),
        ("AUCTION", "AUCTION", True, False),
        ("EDIT", "EDIT", True, False),
        ("CALL", "CALL", False, False),
        ("SUSPENDED", "UNKNOWN", False, False),
        (None, "UNKNOWN", False, False),
    ),
)
def test_official_dlg_flags_are_normalized_fail_closed(raw, normalized, active, new_entry):
    assert normalize_dlg_flag(raw) == normalized
    assert is_dlg_market_active(raw) is active
    assert is_dlg_new_entry_allowed(raw) is new_entry


def test_deal_price_is_usable_live_reference(tmp_path):
    manager = _manager(tmp_path)
    now = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    manager.handle_price_update("EPIC.GOLD", _price_update(now, dlg_flag="DEAL"), received_at=now)
    reference = manager.reference("XAU/USD", now=now)
    assert reference is not None and reference["mid"] == 2500
    assert reference["new_entry_allowed"] is True


@pytest.mark.parametrize("dlg_flag", ("SUSPEND", "CLOSED", "CLOSINGSONLY", "EDIT", "AUCTION", "AUCTIONNOEDIT", "TRADEABLE"))
def test_non_deal_dlg_state_cannot_supply_new_entry_reference(tmp_path, dlg_flag):
    manager = _manager(tmp_path)
    now = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    manager.handle_price_update("EPIC.GOLD", _price_update(now, dlg_flag=dlg_flag), received_at=now)
    assert manager.reference("XAU/USD", now=now) is None


def test_suspend_dlg_blocks_execution_without_http_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("IG_API_KEY", "key")
    monkeypatch.setenv("IG_IDENTIFIER", "id")
    monkeypatch.setenv("IG_PASSWORD", "password")
    transport = Mock(side_effect=AssertionError("HTTP must stay zero"))
    provider = IGMarketDataProvider(cache_path=tmp_path / "ig.sqlite3", transport=transport)
    provider.stream._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    now = datetime.now(UTC)
    provider.stream.handle_price_update(
        "EPIC.GOLD", _price_update(now, dlg_flag="SUSPEND"), received_at=now,
    )
    snapshot = SimpleNamespace(
        symbol="XAU/USD",
        series={Timeframe.M5: SimpleNamespace(latest=Candle(now - timedelta(minutes=5), 1, 2, 1, 1.5))},
    )
    snapshot.get = lambda timeframe: snapshot.series[timeframe]
    result = provider.execution_quality(snapshot, allow_http=True)
    assert result.market_open is False
    transport.assert_not_called()


def test_delay_one_is_telemetried_and_live_reference_fails_safe(tmp_path):
    manager = _manager(tmp_path)
    now = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    manager.handle_price_update("EPIC.GOLD", _price_update(now, delay="1"), received_at=now)
    status = next(item for item in manager.statuses(now=now) if item["symbol"] == "XAU/USD")
    assert status["delayed_price"] is True
    assert manager.reference("XAU/USD", now=now) is None


def test_missing_or_malformed_delay_fails_closed(tmp_path):
    manager = _manager(tmp_path)
    now = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    values = _price_update(now)
    values.pop("DELAY")
    manager.handle_price_update("EPIC.GOLD", values, received_at=now)
    assert manager.reference("XAU/USD", now=now) is None


def test_dealing_status_telemetry_reports_active_and_new_entry(caplog, tmp_path):
    manager = _manager(tmp_path)
    now = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    with caplog.at_level(logging.INFO):
        manager.handle_price_update("EPIC.GOLD", _price_update(now), received_at=now)
    assert "IG_DEALING_STATUS" in caplog.text
    assert "dlg_flag=DEAL" in caplog.text
    assert "market_active=true" in caplog.text
    assert "new_entry_allowed=true" in caplog.text


def test_gap_repair_reads_dlg_market_activity_not_legacy_market_state():
    source = inspect.getsource(IGMarketDataProvider.get_completed_candles)
    assert "dealing_status" in source
    assert "TRADEABLE" not in source
    assert "AUCTION_NO_EDIT" not in source


def test_price_schema_includes_official_delay_field():
    assert PRICE_FIELDS == ("TIMESTAMP", "BIDPRICE1", "ASKPRICE1", "DLG_FLAG", "DELAY")


def test_chart_schema_remains_exact_official_consolidation_fields():
    assert CHART_FIELDS == (
        "UTM", "BID_OPEN", "BID_HIGH", "BID_LOW", "BID_CLOSE",
        "OFR_OPEN", "OFR_HIGH", "OFR_LOW", "OFR_CLOSE",
        "CONS_END", "CONS_TICK_COUNT",
    )


def test_completed_utm_144459900_maps_to_144000_open():
    raw = datetime(2026, 8, 18, 14, 44, 59, 900000, tzinfo=UTC)
    assert completed_m5_open_boundary(int(raw.timestamp() * 1000)) == datetime(
        2026, 8, 18, 14, 40, tzinfo=UTC,
    )


def test_exact_boundary_144500000_maps_to_ended_144000_open():
    raw = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    assert completed_m5_open_boundary(int(raw.timestamp() * 1000)) == datetime(
        2026, 8, 18, 14, 40, tzinfo=UTC,
    )


def test_builder_stores_normalized_m5_open_not_raw_utm(tmp_path):
    store = _store(tmp_path)
    builder = IGChartM5CandleBuilder(store)
    raw = datetime(2026, 8, 18, 14, 44, 59, 900000, tzinfo=UTC)
    candle = builder.on_update("XAU/USD", _chart_update(raw), received_at=raw)
    assert candle is not None
    assert candle.timestamp == datetime(2026, 8, 18, 14, 40, tzinfo=UTC)
    assert candle.timestamp.second == 0 and candle.timestamp.microsecond == 0
    assert candle.timestamp.minute % 5 == 0


def test_exact_boundary_completion_is_accepted_by_builder(tmp_path):
    store = _store(tmp_path)
    builder = IGChartM5CandleBuilder(store)
    raw = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    candle = builder.on_update("XAU/USD", _chart_update(raw), received_at=raw)
    assert candle is not None and candle.timestamp == datetime(2026, 8, 18, 14, 40, tzinfo=UTC)


def test_three_aligned_completed_m5_bars_promote_to_m15(tmp_path):
    store = _store(tmp_path)
    builder = IGChartM5CandleBuilder(store)
    first_open = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    for index in range(3):
        raw = first_open + timedelta(minutes=5 * (index + 1))
        assert builder.on_update("XAU/USD", _chart_update(raw), received_at=raw) is not None
    promoted = store.completed_candles("XAU/USD", Timeframe.M15, 10)
    assert len(promoted) == 1 and promoted[0].timestamp == first_open


def test_twelve_aligned_completed_m5_bars_promote_to_h1(tmp_path):
    store = _store(tmp_path)
    builder = IGChartM5CandleBuilder(store)
    first_open = datetime(2026, 8, 18, 14, tzinfo=UTC)
    for index in range(12):
        raw = first_open + timedelta(minutes=5 * (index + 1))
        assert builder.on_update("XAU/USD", _chart_update(raw), received_at=raw) is not None
    promoted = store.completed_candles("XAU/USD", Timeframe.H1, 10)
    assert len(promoted) == 1 and promoted[0].timestamp == first_open


def test_duplicate_completion_same_normalized_timestamp_is_idempotent(tmp_path):
    store = _store(tmp_path)
    builder = IGChartM5CandleBuilder(store)
    raw_one = datetime(2026, 8, 18, 14, 44, 59, 900000, tzinfo=UTC)
    raw_two = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    builder.on_update("XAU/USD", _chart_update(raw_one), received_at=raw_one)
    builder.on_update("XAU/USD", _chart_update(raw_two), received_at=raw_two)
    assert store.count("XAU/USD", Timeframe.M5) == 1


def test_future_utm_is_rejected_with_timestamp_diagnostic(tmp_path, caplog):
    store = _store(tmp_path)
    builder = IGChartM5CandleBuilder(store)
    received = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    future = received + timedelta(seconds=6)
    with caplog.at_level(logging.WARNING):
        assert builder.on_update("XAU/USD", _chart_update(future), received_at=received) is None
    assert store.count("XAU/USD", Timeframe.M5) == 0
    assert "IG_CHART_TIMESTAMP_REJECT" in caplog.text
    assert "reason=FUTURE_UTM" in caplog.text


def test_premature_completed_bucket_is_rejected(tmp_path, caplog):
    store = _store(tmp_path)
    builder = IGChartM5CandleBuilder(store)
    received = datetime(2026, 8, 18, 14, 40, 1, tzinfo=UTC)
    with caplog.at_level(logging.WARNING):
        assert builder.on_update("XAU/USD", _chart_update(received), received_at=received) is None
    assert "reason=COMPLETED_BOUNDARY_AHEAD_OF_RECEIVE_TIME" in caplog.text


def test_chart_price_update_never_creates_legacy_market_subscription():
    source = inspect.getsource(IGStreamingManager._run)
    assert 'f"PRICE:{account_id}:{epic}"' in source
    assert 'f"CHART:{epic}:5MINUTE"' in source
    assert "MARKET:" not in source
