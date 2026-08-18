"""Delayed PRICE must not contaminate CHART persistence or analysis freshness."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from market_analyst.app import _evaluate_snapshot_freshness
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.ig_provider import IGMarketDataProvider
from market_analyst.ig_streaming import IGStreamingManager
from market_analyst.models import Candle, Timeframe


def _store(tmp_path: Path) -> CommodityCandleStore:
    return CommodityCandleStore(database_url="", sqlite_path=tmp_path / "candles.sqlite3")


def _manager(tmp_path: Path) -> IGStreamingManager:
    manager = IGStreamingManager(SimpleNamespace(configured=False), _store(tmp_path))
    manager._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    return manager


def _price(now: datetime, delay: object, *, dlg_flag: str = "DEAL") -> dict[str, object]:
    return {
        "TIMESTAMP": str(int(now.timestamp() * 1000)),
        "BIDPRICE1": "2499", "ASKPRICE1": "2501",
        "DLG_FLAG": dlg_flag, "DELAY": delay,
    }


def _chart(completed_at: datetime) -> dict[str, object]:
    return {
        "UTM": str(int(completed_at.timestamp() * 1000)),
        "BID_OPEN": "99", "BID_HIGH": "103", "BID_LOW": "97", "BID_CLOSE": "101",
        "OFR_OPEN": "101", "OFR_HIGH": "105", "OFR_LOW": "99", "OFR_CLOSE": "103",
        "CONS_END": "1", "CONS_TICK_COUNT": "20",
    }


def _provider(tmp_path: Path, monkeypatch, transport=None) -> IGMarketDataProvider:
    monkeypatch.setenv("IG_API_KEY", "key")
    monkeypatch.setenv("IG_IDENTIFIER", "id")
    monkeypatch.setenv("IG_PASSWORD", "password")
    return IGMarketDataProvider(
        cache_path=tmp_path / "ig.sqlite3", transport=transport or Mock(),
    )


def test_delay_one_price_is_rejected_with_explicit_reason(tmp_path, caplog):
    manager = _manager(tmp_path)
    now = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    manager.handle_price_update("EPIC.GOLD", _price(now, "1"), received_at=now)
    with caplog.at_level(logging.INFO):
        assert manager.reference("XAU/USD", now=now) is None
        assert manager.reference("XAU/USD", now=now) is None
    assert "IG_REFERENCE_REJECTED | symbol=XAU/USD | reason=DELAYED_PRICE" in caplog.text
    assert caplog.text.count("reason=DELAYED_PRICE") == 1


def test_delay_zero_deal_price_is_live_reference(tmp_path):
    manager = _manager(tmp_path)
    now = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    manager.handle_price_update("EPIC.GOLD", _price(now, "0"), received_at=now)
    reference = manager.reference("XAU/USD", now=now)
    assert reference is not None
    assert reference["mid"] == 2500 and reference["delayed_price"] is False


def test_delayed_price_does_not_discard_valid_completed_chart(tmp_path):
    manager = _manager(tmp_path)
    completed_at = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    manager.handle_price_update(
        "EPIC.GOLD", _price(completed_at, "1"), received_at=completed_at,
    )
    candle = manager.handle_chart_update(
        "EPIC.GOLD", _chart(completed_at), received_at=completed_at,
    )
    assert candle == Candle(datetime(2026, 8, 18, 14, 40, tzinfo=UTC), 100, 104, 98, 102)
    assert manager.store.completed_candles("XAU/USD", Timeframe.M5, 10) == (candle,)
    assert manager.reference("XAU/USD", now=completed_at) is None


def test_stale_chart_remains_persisted_but_is_not_usable_for_analysis(
    tmp_path, monkeypatch, caplog,
):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 17, 50, 5, tzinfo=UTC)
    provider.stream._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    provider.stream.handle_price_update(
        "EPIC.GOLD", _price(now, "1"), received_at=now,
    )
    stale = Candle(datetime(2026, 8, 18, 17, 40, tzinfo=UTC), 100, 102, 99, 101)
    provider.candle_store.upsert("XAU/USD", Timeframe.M5, (stale,), source="IG_STREAM")
    with caplog.at_level(logging.INFO):
        metadata = provider.freshness_metadata(
            "XAU/USD", Timeframe.M5, 260,
            freshness_limit_seconds=600, now=now,
        )
    assert metadata["expected_latest_completed_candle"] == datetime(
        2026, 8, 18, 17, 45, tzinfo=UTC,
    )
    assert metadata["data_fresh"] is False
    assert metadata["usable_for_analysis"] is False
    assert provider.candle_store.completed_candles("XAU/USD", Timeframe.M5, 1) == (stale,)
    assert "IG_CHART_FRESHNESS" in caplog.text
    assert "fresh=false" in caplog.text and "lag_seconds=300.0" in caplog.text
    assert "reason=MISSING_EXPECTED_COMPLETED_M5" in caplog.text


def test_exact_expected_completed_m5_is_usable_with_large_age_limit(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 17, 50, 5, tzinfo=UTC)
    provider.stream._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    provider.stream.handle_price_update(
        "EPIC.GOLD", _price(now, "1"), received_at=now,
    )
    current = Candle(datetime(2026, 8, 18, 17, 45, tzinfo=UTC), 100, 102, 99, 101)
    provider.candle_store.upsert("XAU/USD", Timeframe.M5, (current,), source="IG_STREAM")
    metadata = provider.freshness_metadata(
        "XAU/USD", Timeframe.M5, 260,
        freshness_limit_seconds=900, now=now,
    )
    assert metadata["data_fresh"] is True
    assert metadata["usable_for_analysis"] is True


def test_unknown_market_state_missing_expected_m5_fails_closed(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 17, 50, 5, tzinfo=UTC)
    stale = Candle(datetime(2026, 8, 18, 17, 40, tzinfo=UTC), 100, 102, 99, 101)
    provider.candle_store.upsert("XAU/USD", Timeframe.M5, (stale,), source="IG_STREAM")

    status = provider.stream.dealing_status("XAU/USD")
    assert status is not None and status["price_connected"] is False
    metadata = provider.freshness_metadata(
        "XAU/USD", Timeframe.M5, 260,
        freshness_limit_seconds=900, now=now,
    )

    assert metadata["market_open"] is None
    assert metadata["data_fresh"] is False
    assert metadata["usable_for_analysis"] is False
    assert metadata["freshness_reason"] == "MISSING_EXPECTED_COMPLETED_M5"
    assert provider._canonical_m5_execution("XAU/USD", now=now) is None


def test_market_closed_last_completed_valid_exception_is_preserved(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 17, 50, 5, tzinfo=UTC)
    provider.stream._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    provider.stream.handle_price_update(
        "EPIC.GOLD", _price(now, "1", dlg_flag="CLOSED"), received_at=now,
    )
    old = Candle(datetime(2026, 8, 18, 17, 40, tzinfo=UTC), 100, 102, 99, 101)
    provider.candle_store.upsert("XAU/USD", Timeframe.M5, (old,), source="IG_STREAM")
    metadata = provider.freshness_metadata(
        "XAU/USD", Timeframe.M5, 260,
        freshness_limit_seconds=900, now=now,
    )
    assert metadata["data_fresh"] is True
    assert metadata["freshness_reason"] == "MARKET_CLOSED_LAST_COMPLETED_VALID"


def test_runtime_snapshot_freshness_honors_ig_completed_bar_strictness():
    now = datetime(2026, 8, 18, 17, 50, 5, tzinfo=UTC)
    latest = {
        Timeframe.M5: datetime(2026, 8, 18, 17, 40, tzinfo=UTC),
        Timeframe.M15: datetime(2026, 8, 18, 17, 45, tzinfo=UTC),
        Timeframe.H1: datetime(2026, 8, 18, 17, 0, tzinfo=UTC),
    }

    class Provider:
        def freshness_metadata(self, symbol, timeframe, limit, **kwargs):
            if timeframe == Timeframe.M5:
                return {
                    "expected_latest_completed_candle": datetime(2026, 8, 18, 17, 45, tzinfo=UTC),
                    "market_open": True,
                    "require_expected_match": True,
                }
            return {"market_open": True}

    snapshot = SimpleNamespace(series={
        timeframe: SimpleNamespace(latest=Candle(timestamp, 1, 2, 1, 1.5))
        for timeframe, timestamp in latest.items()
    })
    snapshot.get = lambda timeframe: snapshot.series[timeframe]
    result = _evaluate_snapshot_freshness(
        Provider(), "XAU/USD", snapshot,
        {Timeframe.M5: 900, Timeframe.M15: 1800, Timeframe.H1: 7200}, now,
    )
    assert result["data_fresh"] is False
    assert result["evaluations"][Timeframe.M5].reason == "MISSING_EXPECTED_COMPLETED_M5"


def test_canonical_execution_rejects_missing_expected_active_m5(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 17, 50, 5, tzinfo=UTC)
    provider.stream._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    provider.stream.handle_price_update(
        "EPIC.GOLD", _price(now, "1"), received_at=now,
    )
    stale = Candle(datetime(2026, 8, 18, 17, 40, tzinfo=UTC), 100, 102, 99, 101)
    provider.candle_store.upsert("XAU/USD", Timeframe.M5, (stale,), source="IG_STREAM")
    assert provider._canonical_m5_execution("XAU/USD", now=now) is None


def test_canonical_execution_accepts_exact_expected_active_m5(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 17, 50, 5, tzinfo=UTC)
    provider.stream._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    provider.stream.handle_price_update(
        "EPIC.GOLD", _price(now, "1"), received_at=now,
    )
    current = Candle(datetime(2026, 8, 18, 17, 45, tzinfo=UTC), 100, 102, 99, 101)
    provider.candle_store.upsert("XAU/USD", Timeframe.M5, (current,), source="IG_STREAM")
    quality = provider._canonical_m5_execution("XAU/USD", now=now)
    assert quality is not None and quality.reference_price == 101


def test_current_completed_chart_is_usable_independent_of_price_delay(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    provider.stream._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    provider.stream.handle_price_update("EPIC.GOLD", _price(now, "1"), received_at=now)
    provider.stream.handle_chart_update("EPIC.GOLD", _chart(now), received_at=now)
    metadata = provider.freshness_metadata(
        "XAU/USD", Timeframe.M5, 260,
        freshness_limit_seconds=600, now=now,
    )
    assert metadata["usable_for_analysis"] is True


def test_fresh_canonical_m5_precedes_external_reference_fallback(tmp_path, monkeypatch):
    transport = Mock(side_effect=AssertionError("IG/external HTTP must stay zero"))
    provider = _provider(tmp_path, monkeypatch, transport=transport)
    now = datetime.now(UTC).replace(second=0, microsecond=0)
    canonical = Candle(now - timedelta(minutes=5), 100, 102, 99, 101)
    provider.candle_store.upsert(
        "XAU/USD", Timeframe.M5, (canonical,), source="IG_STREAM",
    )
    provider._markets["XAU/USD"] = None
    provider.stream._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    provider.stream.handle_price_update("EPIC.GOLD", _price(now, "1"), received_at=now)
    snapshot = SimpleNamespace(
        symbol="XAU/USD",
        series={Timeframe.M5: SimpleNamespace(latest=canonical)},
    )
    snapshot.get = lambda timeframe: snapshot.series[timeframe]
    quality = provider.execution_quality(snapshot, allow_http=True)
    assert quality.reference_price == canonical.close
    assert quality.reference_price_source == "IG canonical tamamlanmış M5 kapanışı"
    assert quality.provider == "IG"
    transport.assert_not_called()
