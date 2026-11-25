"""Production IG streaming, persistence, delivery and cost-hardening regressions."""

from __future__ import annotations

import logging
import sqlite3
import sys
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from market_analyst.app import _candidate_gate_audit
from market_analyst.commodity_store import (
    CommodityCandleStore, IG_CANONICAL_SOURCES, aggregate_complete_candles,
)
from market_analyst.ig_provider import IGMarket, IGMarketDataProvider
from market_analyst.ig_streaming import (
    IG_CORE_STREAM_SYMBOLS,
    CHART_FIELDS, PRICE_FIELDS, IGM5CandleBuilder, IGStreamingManager, IG_STREAM_SYMBOLS,
    _stream_timestamp,
)
from market_analyst.memory import AnalysisMemory
from market_analyst.models import Candle, Timeframe
from market_analyst.openai_gateway import OpenAIBudgetBlocked, OpenAIGateway, OpenAIStage
from market_analyst.web_research import OpenAITradeWebResearcher
from market_analyst.provider_router import HybridMarketDataProvider


def _store(tmp_path: Path) -> CommodityCandleStore:
    return CommodityCandleStore(database_url="", sqlite_path=tmp_path / "candles.sqlite3")


def _tick(builder, symbol, minute, bid, offer, *, base=None, received=None):
    base = base or datetime(2026, 8, 18, 10, tzinfo=UTC)
    timestamp = base + timedelta(minutes=minute)
    return builder.on_tick(symbol, bid, offer, timestamp, received_at=received or timestamp)


def test_midpoint_ticks_create_completed_utc_aligned_m5_ohlc(tmp_path):
    store = _store(tmp_path)
    builder = IGM5CandleBuilder(store)
    assert _tick(builder, "XAU/USD", 1, 99, 101) is None
    assert _tick(builder, "XAU/USD", 2, 101, 103) is None
    assert _tick(builder, "XAU/USD", 3, 97, 99) is None
    completed = _tick(builder, "XAU/USD", 5, 104, 106)
    assert completed is not None
    assert completed.timestamp == datetime(2026, 8, 18, 10, tzinfo=UTC)
    assert (completed.open, completed.high, completed.low, completed.close) == (100, 102, 98, 98)
    assert store.completed_candles("XAU/USD", Timeframe.M5, 10) == (completed,)


@pytest.mark.parametrize("bid,offer", ((None, 2), (2, None), (0, 2), (3, 2)))
def test_invalid_stream_prices_are_dropped(tmp_path, bid, offer):
    builder = IGM5CandleBuilder(_store(tmp_path))
    assert _tick(builder, "XAG/USD", 0, bid, offer) is None
    assert builder.open_candle("XAG/USD") is None
    assert builder.invalid_ticks == 1


def test_open_bucket_is_not_analyzer_visible_until_next_bucket(tmp_path):
    store = _store(tmp_path)
    builder = IGM5CandleBuilder(store)
    _tick(builder, "WTI", 0, 79, 81)
    assert builder.open_candle("WTI") is not None
    assert store.completed_candles("WTI", Timeframe.M5, 10) == ()


def test_duplicate_out_of_order_and_future_ticks_do_not_corrupt_candle(tmp_path):
    store = _store(tmp_path)
    builder = IGM5CandleBuilder(store)
    base = datetime(2026, 8, 18, 10, tzinfo=UTC)
    _tick(builder, "BRENT", 1, 99, 101, base=base)
    _tick(builder, "BRENT", 1, 99, 101, base=base)
    _tick(builder, "BRENT", 0, 49, 51, base=base, received=base + timedelta(minutes=1))
    future = base + timedelta(minutes=20)
    assert builder.on_tick("BRENT", 1, 2, future, received_at=base) is None
    completed = _tick(builder, "BRENT", 5, 101, 103, base=base)
    assert (completed.open, completed.high, completed.low, completed.close) == (100, 100, 100, 100)
    assert (builder.duplicate_ticks, builder.out_of_order_ticks, builder.future_ticks) == (1, 1, 1)


def test_candle_store_restart_and_idempotent_upsert(tmp_path):
    path = tmp_path / "persistent.sqlite3"
    first = CommodityCandleStore(database_url="", sqlite_path=path)
    candle = Candle(datetime.now(UTC).replace(second=0, microsecond=0), 1, 2, .5, 1.5)
    first.upsert("NATGAS", Timeframe.M5, (candle,), source="IG_STREAM")
    first.upsert("NATGAS", Timeframe.M5, (candle,), source="IG_STREAM")
    restarted = CommodityCandleStore(database_url="", sqlite_path=path)
    assert restarted.completed_candles("NATGAS", Timeframe.M5, 10) == (candle,)
    assert restarted.count("NATGAS", Timeframe.M5) == 1


def test_postgres_backend_contract_preserves_history_across_store_restart(tmp_path, monkeypatch):
    database = tmp_path / "fake_postgres.sqlite3"

    class FakePostgresConnection:
        __module__ = "psycopg"
        def __init__(self):
            self.connection = sqlite3.connect(database)
        def execute(self, statement, params=()):
            normalized = tuple(
                item.isoformat() if isinstance(item, datetime) else item
                for item in params
            )
            return self.connection.execute(statement.replace("%s", "?"), normalized)
        def commit(self):
            self.connection.commit()
        def close(self):
            self.connection.close()

    fake_psycopg = SimpleNamespace(connect=lambda *_args, **_kwargs: FakePostgresConnection())
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    candle = Candle(datetime.now(UTC).replace(second=0, microsecond=0), 1, 2, .5, 1.5)
    first = CommodityCandleStore(database_url="postgresql://redacted", sqlite_path=tmp_path / "unused.sqlite3")
    first.upsert("XAG/USD", Timeframe.M5, (candle,), source="IG_STREAM")
    restarted = CommodityCandleStore(database_url="postgresql://redacted", sqlite_path=tmp_path / "unused2.sqlite3")
    assert restarted.backend == "postgres"
    assert restarted.completed_candles("XAG/USD", Timeframe.M5, 10) == (candle,)


def test_canonical_series_accepts_only_ig_family_and_prefers_stream(tmp_path):
    store = _store(tmp_path)
    timestamp = datetime.now(UTC).replace(second=0, microsecond=0)
    store.upsert("XAU/USD", Timeframe.M5, (Candle(timestamp, 1, 2, 1, 1.5),), source="IG_REST")
    stream = Candle(timestamp, 10, 11, 9, 10.5)
    store.upsert("XAU/USD", Timeframe.M5, (stream,), source="IG_STREAM")
    store.upsert("XAU/USD", Timeframe.M5, (Candle(timestamp + timedelta(minutes=5), 50, 51, 49, 50),), source="YFINANCE")
    assert store.completed_candles("XAU/USD", Timeframe.M5, 10, sources=IG_CANONICAL_SOURCES) == (stream,)


def test_m5_to_m15_requires_three_contiguous_completed_inputs():
    start = datetime(2026, 8, 18, 10, tzinfo=UTC)
    full = tuple(Candle(start + timedelta(minutes=5 * i), 10 + i, 12 + i, 9 + i, 11 + i) for i in range(3))
    result = aggregate_complete_candles(full, Timeframe.M5, Timeframe.M15, now=start + timedelta(minutes=20))
    assert len(result) == 1
    assert (result[0].open, result[0].high, result[0].low, result[0].close) == (10, 14, 9, 13)
    assert aggregate_complete_candles(full[::2], Timeframe.M5, Timeframe.M15, now=start + timedelta(minutes=20)) == ()


def test_h1_to_h4_and_daily_to_weekly_completed_aggregation():
    start = datetime(2026, 8, 17, tzinfo=UTC)
    hours = tuple(Candle(start + timedelta(hours=i), 1, 3, .5, 2) for i in range(4))
    assert len(aggregate_complete_candles(hours, Timeframe.H1, Timeframe.H4, now=start + timedelta(hours=5))) == 1
    days = tuple(Candle(start + timedelta(days=i), 1, 3 + i, .5, 2 + i) for i in range(5))
    weekly = aggregate_complete_candles(days, Timeframe.DAILY, Timeframe.WEEKLY, now=start + timedelta(days=7))
    assert len(weekly) == 1 and weekly[0].close == 6


def test_stream_manager_subscribes_exactly_discovered_five_epics(tmp_path):
    markets = {
        symbol: IGMarket(symbol, symbol, f"DISCOVERED.{index}", symbol.replace("/", ""))
        for index, symbol in enumerate(IG_STREAM_SYMBOLS)
    }
    provider = SimpleNamespace(
        configured=True, authenticate=lambda force=False: True,
        lightstreamer_endpoint="https://stream.example", account_id="account",
        streaming_password="CST-x|XST-y", discover_market=lambda symbol: markets[symbol],
    )
    captured = {}

    class Connection:
        def __init__(self, endpoint, account, password, subscriptions, update, status):
            captured.update(
                endpoint=endpoint, account=account, password=password,
                subscriptions=subscriptions,
            )
        def start(self):
            return None
        def wait(self, stop):
            stop.set()
        def close(self):
            return None

    manager = IGStreamingManager(provider, _store(tmp_path), transport_factory=Connection)
    assert manager.start()
    manager._thread.join(timeout=2)
    price, chart = captured["subscriptions"]
    assert set(price.items) == {
        f"PRICE:account:{market.ig_epic}" for market in markets.values()
    }
    assert set(chart.items) == {
        f"CHART:{market.ig_epic}:5MINUTE" for symbol,market in markets.items()
        if symbol in IG_CORE_STREAM_SYMBOLS
    }
    assert price.fields == PRICE_FIELDS and price.data_adapter == "Pricing"
    assert chart.fields == CHART_FIELDS
    assert all(not item.startswith("MARKET:") for spec in (price, chart) for item in spec.items)


def test_fresh_stream_midpoint_has_execution_reference_priority(tmp_path, monkeypatch):
    monkeypatch.setenv("IG_API_KEY", "key")
    monkeypatch.setenv("IG_IDENTIFIER", "id")
    monkeypatch.setenv("IG_PASSWORD", "pw")
    provider = IGMarketDataProvider(cache_path=tmp_path / "ig.sqlite3", transport=Mock(side_effect=AssertionError("HTTP must be zero")))
    provider.stream._epic_to_symbol = {"EPIC.GOLD": "XAU/USD"}
    now = datetime.now(UTC)
    provider.stream.handle_price_update("EPIC.GOLD", {
        "TIMESTAMP": str(int(now.timestamp() * 1000)),
        "BIDPRICE1": "2499.8", "ASKPRICE1": "2500.2", "DLG_FLAG": "DEAL", "DELAY": "0",
    }, received_at=now)
    snapshot = SimpleNamespace(symbol="XAU/USD", series={Timeframe.M5: SimpleNamespace(latest=Candle(now - timedelta(minutes=5), 1, 2, 1, 1.5))})
    quality = provider.execution_quality(snapshot, allow_http=True)
    assert quality.reference_price == 2500
    assert quality.provider == "ig_stream"


def test_stale_stream_quote_is_not_returned(tmp_path, monkeypatch):
    monkeypatch.setenv("IG_STREAM_REFERENCE_MAX_AGE_SEC", "1")
    provider = SimpleNamespace(configured=False)
    manager = IGStreamingManager(provider, _store(tmp_path))
    manager._epic_to_symbol = {"EPIC": "WTI"}
    old = datetime.now(UTC) - timedelta(seconds=5)
    manager.handle_price_update("EPIC", {
        "TIMESTAMP": str(int(old.timestamp() * 1000)),
        "BIDPRICE1": 70, "ASKPRICE1": 72, "DLG_FLAG": "DEAL", "DELAY": "0",
    }, received_at=old)
    assert manager.reference("WTI") is None


def test_direct_ig_resolution_mapping_is_not_lower_timeframe_expansion():
    assert IGMarketDataProvider._SOURCE == {
        Timeframe.WEEKLY: ("WEEK", 604800), Timeframe.DAILY: ("DAY", 86400),
        Timeframe.H4: ("HOUR_4", 14400), Timeframe.H1: ("HOUR", 3600),
        Timeframe.M15: ("MINUTE_15", 900), Timeframe.M5: ("MINUTE_5", 300),
    }


def test_canonical_ready_commodity_makes_zero_historical_td_and_yahoo_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("IG_API_KEY", "key")
    monkeypatch.setenv("IG_IDENTIFIER", "id")
    monkeypatch.setenv("IG_PASSWORD", "pw")
    transport = Mock(side_effect=AssertionError("IG HTTP must be zero"))
    ig = IGMarketDataProvider(cache_path=tmp_path / "ig.sqlite3", transport=transport)
    ig._markets["XAU/USD"] = IGMarket("XAU/USD", "Gold", "DISCOVERED.GOLD", "XAUUSD")
    latest = datetime.now(UTC).replace(second=0, microsecond=0) - timedelta(minutes=5)
    candles = tuple(
        Candle(latest - timedelta(minutes=5 * index), 1, 2, .5, 1.5)
        for index in reversed(range(260))
    )
    ig.candle_store.upsert("XAU/USD", Timeframe.M5, candles, source="IG_STREAM")
    td, yahoo = Mock(), Mock()
    router = HybridMarketDataProvider(td, yahoo, ig)
    result = router.get_completed_candles("XAU/USD", Timeframe.M5, 260)
    assert len(result) == 260
    assert transport.call_count == 0
    td.get_completed_candles.assert_not_called()
    yahoo.get_completed_candles.assert_not_called()


def test_ig_update_time_is_interpreted_as_uk_local_then_normalized_to_utc():
    received = datetime(2026, 8, 18, 14, 31, tzinfo=UTC)  # BST is UTC+1.
    parsed, source = _stream_timestamp({"UPDATE_TIME": "15:30:00"}, received)
    assert parsed == datetime(2026, 8, 18, 14, 30, tzinfo=UTC)
    assert source == "IG_UPDATE_TIME_UK_LOCAL"


def test_bootstrap_budget_and_historical_reserve_are_enforced(tmp_path, monkeypatch):
    monkeypatch.setenv("IG_COMMODITY_BOOTSTRAP_MAX_POINTS", "8000")
    monkeypatch.setenv("IG_HISTORICAL_RESERVE_POINTS", "1500")
    monkeypatch.setenv("IG_HISTORICAL_ALLOWANCE_REMAINING", "1600")
    provider = IGMarketDataProvider(cache_path=tmp_path / "ig.sqlite3")
    assert provider._bootstrap_network_permitted(100) is True
    assert provider._bootstrap_network_permitted(101) is False


def test_telegram_delivery_metadata_is_separate_from_actionable_record(tmp_path):
    from test_openai_cost_gateway import _candidate
    from market_analyst.models import SetupQuality

    memory = AnalysisMemory(tmp_path / "memory.sqlite3")
    signal_id = memory.record(_candidate("XAU/USD", 88, SetupQuality.A_PLUS))
    memory.record_delivery(signal_id, attempted=True, sent=False, error_type="TIMEOUT", http_status=None)
    with closing(sqlite3.connect(memory.database_path)) as connection:
        row = connection.execute(
            "SELECT decision,telegram_attempted,telegram_sent,telegram_error_type FROM analyses WHERE id=?",
            (signal_id,),
        ).fetchone()
    assert row == ("BUY", 1, 0, "TIMEOUT")


def test_telegram_result_preserves_confirmed_http_status(monkeypatch):
    import json
    import telegram_engine

    class Response:
        status = 200
        def getcode(self): return 200
        def read(self): return json.dumps({"ok": True}).encode()
        def __enter__(self): return self
        def __exit__(self, *_args): return None

    response = Response()
    monkeypatch.setenv("V2_TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("TG_BOT_TOKEN", "secret")
    monkeypatch.setenv("TG_CHAT_ID", "chat")
    monkeypatch.setattr(telegram_engine, "urlopen", lambda *_args, **_kwargs: response)
    result = telegram_engine.send_telegram_result("test")
    assert result.success is True and result.http_status == 200 and result.error_type is None


def test_web_search_context_defaults_low_and_accepts_supported_override(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_WEB_SEARCH_CONTEXT_SIZE", raising=False)
    assert OpenAITradeWebResearcher(tmp_path / "one.db", api_key="").search_context_size == "low"
    monkeypatch.setenv("OPENAI_WEB_SEARCH_CONTEXT_SIZE", "high")
    assert OpenAITradeWebResearcher(tmp_path / "two.db", api_key="").search_context_size == "high"
    monkeypatch.setenv("OPENAI_WEB_SEARCH_CONTEXT_SIZE", "invalid")
    assert OpenAITradeWebResearcher(tmp_path / "three.db", api_key="").search_context_size == "low"


def test_openai_daily_call_limit_env_ten_is_honored(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_CALLS_PER_DAY", "10")
    assert OpenAIGateway(tmp_path / "guard.db").max_calls_per_day == 10


def test_estimated_stage_reserve_blocks_before_http_and_is_not_real_usage(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_MAX_INPUT_TOKENS_PER_DAY", "100")
    monkeypatch.setenv("OPENAI_WEB_ESTIMATED_INPUT_RESERVE", "20")
    monkeypatch.setenv("OPENAI_FINAL_INPUT_TOKEN_OVERFLOW", "0")
    gateway = OpenAIGateway(tmp_path / "guard.db")
    with closing(sqlite3.connect(gateway.database_path)) as connection, connection:
        connection.execute(
            "INSERT INTO openai_request_budget VALUES(?,?,?,?)",
            (gateway._budget_day().isoformat(), 0, 81, 0),
        )
    gateway.begin_scan("instance", 1)
    client = SimpleNamespace(responses=SimpleNamespace(create=Mock()))
    with pytest.raises(OpenAIBudgetBlocked) as error:
        gateway.responses_create(
            stage=OpenAIStage.WEB_RESEARCH, model="gpt-5-mini", operation="web",
            client=client, request_kwargs={},
        )
    assert error.value.reason == "ESTIMATED_FINAL_INPUT_TOKEN_RESERVE"
    assert client.responses.create.call_count == 0
    assert gateway.budget_status().input_tokens_used == 81


def test_gate_audit_is_diagnostic_only_and_deterministic():
    first = _candidate_gate_audit("TREND_ALIGNMENT")
    second = _candidate_gate_audit("TREND_ALIGNMENT")
    assert first == second
    assert first["trend"] == "BLOCK"
    assert first["volatility"] == "PASS"
    assert first["execution"] == "PASS"
    assert all(
        value == "NOT_EVALUATED"
        for key, value in first.items()
        if key not in {"volatility", "execution", "trend"}
    )
