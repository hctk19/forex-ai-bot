"""Delayed PRICE must not contaminate CHART persistence or analysis freshness."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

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


def _price(now: datetime, delay: object) -> dict[str, object]:
    return {
        "TIMESTAMP": str(int(now.timestamp() * 1000)),
        "BIDPRICE1": "2499", "ASKPRICE1": "2501",
        "DLG_FLAG": "DEAL", "DELAY": delay,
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
    now = datetime(2026, 8, 18, 14, 45, tzinfo=UTC)
    stale = Candle(datetime(2026, 8, 18, 14, 20, tzinfo=UTC), 100, 102, 99, 101)
    provider.candle_store.upsert("XAU/USD", Timeframe.M5, (stale,), source="IG_STREAM")
    with caplog.at_level(logging.INFO):
        metadata = provider.freshness_metadata(
            "XAU/USD", Timeframe.M5, 260,
            freshness_limit_seconds=600, now=now,
        )
    assert metadata["expected_latest_completed_candle"] == datetime(
        2026, 8, 18, 14, 40, tzinfo=UTC,
    )
    assert metadata["usable_for_analysis"] is False
    assert provider.candle_store.completed_candles("XAU/USD", Timeframe.M5, 1) == (stale,)
    assert "IG_CHART_FRESHNESS" in caplog.text
    assert "fresh=false" in caplog.text and "lag_seconds=1200.0" in caplog.text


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
