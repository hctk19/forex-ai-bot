"""Narrow production compatibility regressions for IG streaming and telemetry."""

from __future__ import annotations

import hashlib
import logging
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from market_analyst.app import (
    _candidate_gate_audit, _log_near_misses, _log_signal_funnel,
)
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.ig_provider import IGMarket, IGMarketDataProvider
from market_analyst.ig_streaming import (
    CHART_FIELDS, PRICE_FIELDS, IG_STREAM_SYMBOLS,
    IGChartM5CandleBuilder, IGStreamingManager,
    LightstreamerSDKConnection, StreamSubscription, _epoch_millis,
)
from market_analyst.models import Candle, Decision, SetupQuality, Timeframe


def _store(tmp_path: Path) -> CommodityCandleStore:
    return CommodityCandleStore(database_url="", sqlite_path=tmp_path / "candles.sqlite3")


def _chart_values(timestamp: datetime, *, completed: object = "1") -> dict[str, object]:
    return {
        "UTM": str(int((timestamp + timedelta(minutes=5)).timestamp() * 1000)),
        "BID_OPEN": "99", "BID_HIGH": "103", "BID_LOW": "97", "BID_CLOSE": "101",
        "OFR_OPEN": "101", "OFR_HIGH": "105", "OFR_LOW": "99", "OFR_CLOSE": "103",
        "CONS_END": completed, "CONS_TICK_COUNT": "42",
    }


def _manager(tmp_path: Path) -> IGStreamingManager:
    manager = IGStreamingManager(SimpleNamespace(configured=False), _store(tmp_path))
    manager._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    return manager


def test_price_epoch_milliseconds_are_normalized_to_utc():
    expected = datetime(2026, 8, 18, 10, 5, tzinfo=UTC)
    assert _epoch_millis(int(expected.timestamp() * 1000)) == expected


def test_price_update_supplies_midpoint_reference_without_writing_m5(tmp_path):
    manager = _manager(tmp_path)
    now = datetime(2026, 8, 18, 10, 5, tzinfo=UTC)
    manager.handle_price_update("EPIC.GOLD", {
        "TIMESTAMP": int(now.timestamp() * 1000),
        "BIDPRICE1": "2499", "ASKPRICE1": "2501", "DLG_FLAG": "DEAL", "DELAY": "0",
    }, received_at=now)
    assert manager.reference("XAU/USD", now=now)["mid"] == 2500
    assert manager.store.completed_candles("XAU/USD", Timeframe.M5, 10) == ()


@pytest.mark.parametrize("bid,ask", ((None, 2), (2, None), (0, 2), (3, 2), ("bad", 2)))
def test_price_bad_or_crossed_values_are_rejected(tmp_path, bid, ask):
    manager = _manager(tmp_path)
    now = datetime(2026, 8, 18, 10, 5, tzinfo=UTC)
    manager.handle_price_update("EPIC.GOLD", {
        "TIMESTAMP": int(now.timestamp() * 1000),
        "BIDPRICE1": bid, "ASKPRICE1": ask, "DLG_FLAG": "DEAL", "DELAY": "0",
    }, received_at=now)
    assert manager.reference("XAU/USD", now=now) is None


def test_chart_does_not_store_incomplete_consolidation(tmp_path):
    store = _store(tmp_path)
    builder = IGChartM5CandleBuilder(store)
    start = datetime(2026, 8, 18, 10, tzinfo=UTC)
    assert builder.on_update("XAU/USD", _chart_values(start, completed="0"), received_at=start + timedelta(minutes=5)) is None
    assert store.completed_candles("XAU/USD", Timeframe.M5, 10) == ()


def test_chart_completed_midpoint_ohlc_is_canonical_m5(tmp_path):
    store = _store(tmp_path)
    builder = IGChartM5CandleBuilder(store)
    start = datetime(2026, 8, 18, 10, tzinfo=UTC)
    candle = builder.on_update("XAU/USD", _chart_values(start), received_at=start + timedelta(minutes=5))
    assert candle == Candle(start, 100, 104, 98, 102)
    assert store.completed_candles("XAU/USD", Timeframe.M5, 10) == (candle,)


@pytest.mark.parametrize("field,value", (("BID_HIGH", "bad"), ("OFR_LOW", "0"), ("OFR_CLOSE", "98")))
def test_chart_bad_ohlc_is_rejected(tmp_path, field, value):
    store = _store(tmp_path)
    values = _chart_values(datetime(2026, 8, 18, 10, tzinfo=UTC))
    values[field] = value
    assert IGChartM5CandleBuilder(store).on_update(
        "XAU/USD", values, received_at=datetime(2026, 8, 18, 10, 5, tzinfo=UTC),
    ) is None
    assert store.completed_candles("XAU/USD", Timeframe.M5, 10) == ()


def test_manager_builds_exact_price_and_chart_targets_on_one_connection(tmp_path):
    symbols = IG_STREAM_SYMBOLS
    markets = {
        symbol: IGMarket(symbol, symbol, f"EPIC.{index}", symbol.replace("/", ""))
        for index, symbol in enumerate(symbols)
    }
    provider = SimpleNamespace(
        configured=True, authenticate=lambda force=False: True,
        lightstreamer_endpoint="https://stream", account_id="CURRENT-ACCOUNT",
        streaming_password="tokens", discover_market=lambda symbol: markets[symbol],
    )
    captured = []

    class Connection:
        def __init__(self, endpoint, account, password, subscriptions, update, status):
            captured.append((endpoint, account, subscriptions))
        def start(self): pass
        def wait(self, stop): stop.set()
        def close(self): pass

    manager = IGStreamingManager(provider, _store(tmp_path), transport_factory=Connection)
    manager._run()
    assert len(captured) == 1
    _, account, subscriptions = captured[0]
    price, chart = subscriptions
    assert account == "CURRENT-ACCOUNT"
    assert price.items == tuple(
        f"PRICE:CURRENT-ACCOUNT:EPIC.{index}" for index in range(len(symbols))
    )
    assert chart.items == tuple(
        f"CHART:EPIC.{index}:5MINUTE" for index in range(len(symbols))
    )
    assert price.fields == PRICE_FIELDS and price.data_adapter == "Pricing"
    assert chart.fields == CHART_FIELDS and chart.data_adapter == "DEFAULT"
    assert not any(item.startswith("MARKET:") for spec in subscriptions for item in spec.items)


def test_sdk_applies_pricing_data_adapter_to_price_subscription(monkeypatch):
    made = []

    class FakeSubscription:
        def __init__(self, mode, items, fields):
            self.mode, self.items, self.fields = mode, items, fields
            self.adapter = None
            made.append(self)
        def setDataAdapter(self, adapter): self.adapter = adapter
        def addListener(self, listener): self.listener = listener

    class Details:
        def setUser(self, value): self.user = value
        def setPassword(self, value): self.password = value

    class FakeClient:
        def __init__(self, endpoint, adapter):
            self.connectionDetails = Details()
        def addListener(self, listener): self.listener = listener
        def subscribe(self, subscription): pass
        def connect(self): pass
        def unsubscribe(self, subscription): pass
        def disconnect(self): pass

    package = ModuleType("lightstreamer")
    client_module = ModuleType("lightstreamer.client")
    client_module.LightstreamerClient = FakeClient
    client_module.Subscription = FakeSubscription
    monkeypatch.setitem(sys.modules, "lightstreamer", package)
    monkeypatch.setitem(sys.modules, "lightstreamer.client", client_module)
    specs = (
        StreamSubscription("PRICE", ("PRICE:a:e",), PRICE_FIELDS, "Pricing"),
        StreamSubscription("CHART", ("CHART:e:5MINUTE",), CHART_FIELDS, "DEFAULT"),
    )
    connection = LightstreamerSDKConnection("url", "a", "p", specs, Mock(), Mock())
    connection.start()
    assert [item.adapter for item in made] == ["Pricing", "DEFAULT"]


def test_reconnect_cycle_forces_fresh_authentication(tmp_path):
    auth_calls = []
    provider = SimpleNamespace(
        configured=True,
        authenticate=lambda force=False: auth_calls.append(force) or True,
        lightstreamer_endpoint="url", account_id="account", streaming_password="tokens",
        discover_market=lambda symbol: IGMarket(symbol, symbol, f"EPIC.{symbol}", symbol),
    )
    waits = 0

    class Connection:
        def __init__(self, *args): pass
        def start(self): pass
        def wait(self, stop):
            nonlocal waits
            waits += 1
            if waits == 2:
                stop.set()
        def close(self): pass

    manager = IGStreamingManager(provider, _store(tmp_path), transport_factory=Connection)
    manager._sleep_interruptibly = lambda seconds: None
    manager._run()
    assert auth_calls == [False, True]


def test_healthy_stream_does_not_create_auth_storm(tmp_path):
    auth_calls = []
    provider = SimpleNamespace(
        configured=True,
        authenticate=lambda force=False: auth_calls.append(force) or True,
        lightstreamer_endpoint="url", account_id="account", streaming_password="tokens",
        discover_market=lambda symbol: IGMarket(symbol, symbol, f"EPIC.{symbol}", symbol),
    )

    class Connection:
        def __init__(self, *args): pass
        def start(self): pass
        def wait(self, stop): stop.set()
        def close(self): pass

    IGStreamingManager(provider, _store(tmp_path), transport_factory=Connection)._run()
    assert auth_calls == [False]


def _provider(tmp_path: Path, monkeypatch) -> IGMarketDataProvider:
    monkeypatch.setenv("IG_API_KEY", "key")
    monkeypatch.setenv("IG_IDENTIFIER", "id")
    monkeypatch.setenv("IG_PASSWORD", "password")
    provider = IGMarketDataProvider(cache_path=tmp_path / "ig.sqlite3", transport=Mock())
    provider._markets["XAU/USD"] = IGMarket("XAU/USD", "Gold", "EPIC.GOLD", "XAUUSD")
    return provider


def _daily_history(latest: datetime, count: int = 260) -> tuple[Candle, ...]:
    return tuple(
        Candle(latest - timedelta(days=index), 100, 102, 99, 101)
        for index in reversed(range(count))
    )


def _price_payload(timestamp: datetime) -> dict[str, object]:
    price = lambda value: {"bid": value, "ask": value}
    return {"prices": [{
        "snapshotTimeUTC": timestamp.isoformat(),
        "openPrice": price(100), "highPrice": price(102),
        "lowPrice": price(99), "closePrice": price(101),
    }]}


def test_daily_sparse_repair_requests_only_one_missing_close(tmp_path, monkeypatch, caplog):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 12, tzinfo=UTC)
    latest = datetime(2026, 8, 16, tzinfo=UTC)
    candles = _daily_history(latest)
    provider.candle_store.upsert("XAU/USD", Timeframe.DAILY, candles, source="IG_REST")
    provider._request = Mock(return_value=_price_payload(datetime(2026, 8, 17, tzinfo=UTC)))
    with caplog.at_level(logging.INFO):
        result = provider._maintain_sparse_close("XAU/USD", Timeframe.DAILY, 260, candles, now=now)
    assert len(result) == 260 and result[-1].timestamp == datetime(2026, 8, 17, tzinfo=UTC)
    assert "/DAY/1" in provider._request.call_args.args[1]
    assert "points_requested=1" in caplog.text


def test_weekly_sparse_repair_requests_only_one_missing_close(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 12, tzinfo=UTC)
    expected = datetime(2026, 8, 10, tzinfo=UTC)
    latest = expected - timedelta(days=7)
    candles = tuple(
        Candle(latest - timedelta(days=7 * index), 100, 102, 99, 101)
        for index in reversed(range(260))
    )
    provider._request = Mock(return_value=_price_payload(expected))
    provider._maintain_sparse_close("XAU/USD", Timeframe.WEEKLY, 260, candles, now=now)
    assert "/WEEK/1" in provider._request.call_args.args[1]


def test_sparse_repair_does_not_repeat_within_same_expected_boundary(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    now = datetime(2026, 8, 18, 12, tzinfo=UTC)
    candles = _daily_history(datetime(2026, 8, 16, tzinfo=UTC))
    provider._request = Mock(return_value={"prices": []})
    provider._maintain_sparse_close("XAU/USD", Timeframe.DAILY, 260, candles, now=now)
    provider._maintain_sparse_close("XAU/USD", Timeframe.DAILY, 260, candles, now=now)
    assert provider._request.call_count == 1


def test_sparse_repair_historical_circuit_open_makes_zero_http(tmp_path, monkeypatch, caplog):
    provider = _provider(tmp_path, monkeypatch)
    provider._historical_circuit_reason = "ACCOUNT_HISTORICAL_ALLOWANCE_EXCEEDED"
    provider._historical_circuit_until = time.monotonic() + 60
    provider._request = Mock(side_effect=AssertionError("HTTP must be zero"))
    candles = _daily_history(datetime(2026, 8, 16, tzinfo=UTC))
    with caplog.at_level(logging.INFO):
        provider._maintain_sparse_close(
            "XAU/USD", Timeframe.DAILY, 260, candles,
            now=datetime(2026, 8, 18, 12, tzinfo=UTC),
        )
    provider._request.assert_not_called()
    assert "IG_SPARSE_CLOSE_REPAIR_DEFERRED" in caplog.text


def test_gate_audit_marks_after_first_blocker_not_evaluated():
    audit = _candidate_gate_audit("STRUCTURE_GATE")
    assert audit["volatility"] == "PASS"
    assert audit["execution"] == "PASS"
    assert audit["trend"] == "PASS"
    assert audit["structure"] == "BLOCK"
    assert all(
        audit[name] == "NOT_EVALUATED"
        for name in ("price_action", "correlation", "stop", "targets", "min_rr")
    )


def test_gate_audit_known_first_blocker_is_block_and_unknown_future_is_not_pass():
    audit = _candidate_gate_audit("TREND_ALIGNMENT")
    assert audit["trend"] == "BLOCK"
    assert audit["volatility"] == "PASS"
    assert audit["execution"] == "PASS"
    assert all(
        audit[name] == "NOT_EVALUATED"
        for name in ("structure", "price_action", "correlation", "stop", "targets", "min_rr")
    )


def test_signal_funnel_reports_zero_correlation_pass_without_candidates(caplog):
    with caplog.at_level(logging.INFO):
        _log_signal_funnel([], {}, {})
    assert "correlation_pass=0" in caplog.text


def test_near_miss_reports_known_first_failed_gate_count(caplog):
    analysis = SimpleNamespace(
        asset="XAU/USD", setup_quality=SetupQuality.A, confidence=80,
        trade_plan_validation=None, decision=Decision.WAIT,
    )
    pending = [{
        "raw_direction": "BUY", "analysis": analysis,
        "diagnostic": {"blocked_at": "TREND_ALIGNMENT"},
    }]
    with caplog.at_level(logging.INFO):
        _log_near_misses(pending)
    assert "failed_gate_count=1" in caplog.text


def test_strategy_files_match_authorized_signal_starvation_baseline():
    expected = {
        # The authorized micro-cluster patch keeps RR unchanged, permits at
        # most two weak/near M5 barriers behind strict evidence, and blocks an
        # explicitly closed market before trade-plan construction. Dedicated
        # regressions keep third-M5 and M15/H1/H4 confluence as hard blocks.
            "decision.py": "ced1c6f71620c40844baa254e99e774de4524c87710b9dce1cefef85c06b4e67",
        "multi_timeframe.py": "3513eebbb8d32e56f2eb79fc8af414a14a514fd6d6698437dafd7ede4888bbad",
            "trade_plan.py": "c509a3b2f538505f8ef64eadac6b02a6c4c766ba2114ce519d84c2401f740273",
        "price_action.py": "83deff8ae617df067921b1a2c220befcdd3b59557d9d407089dd36cc54825c3b",
        "market_structure.py": "f3c381f23410187bd226a4e839e140a26ca326ba5b3da3aad12c22df725bf95e",
        "technical_evidence.py": "15789382d765b130996cc79c755c63f9e6568cf756f70bf7ccbb391c38a68cce",
        "volatility.py": "608a4732d212bf13e68ed57fd3f862b07e7984b527999296ecff2996de83218c",
    }
    package = Path(__file__).parents[1] / "market_analyst"
    actual = {
        name: hashlib.sha256((package / name).read_bytes()).hexdigest()
        for name in expected
    }
    assert actual == expected
