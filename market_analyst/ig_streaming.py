"""Long-lived IG PRICE/CHART Lightstreamer ingestion for audited instruments."""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time as datetime_time, timedelta
from typing import Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from .commodity_store import CommodityCandleStore, aggregate_complete_candles
from .models import Candle, Timeframe


LOG = logging.getLogger("market_analyst.ig_stream")
IG_COMMODITY_STREAM_SYMBOLS = ("XAU/USD", "XAG/USD", "WTI", "BRENT", "NATGAS")
IG_INDEX_STREAM_SYMBOLS = (
    "GER40", "UK100", "US30", "NAS100", "SPX500",
    "JPN225", "FRA40", "EU50", "AUS200", "HK50",
)
from .assets import PROFILES as _STREAM_PROFILES
IG_FOREX_STREAM_SYMBOLS=tuple(s for s,p in _STREAM_PROFILES.items() if p.asset_class.value=="forex")
IG_CORE_STREAM_SYMBOLS=(
    IG_COMMODITY_STREAM_SYMBOLS+IG_INDEX_STREAM_SYMBOLS
    if os.getenv("IG_INDEX_INTRADAY_ENABLED","true").strip().lower()=="true"
    else IG_COMMODITY_STREAM_SYMBOLS)
# Observed IG quota counts subscribed items, not just SDK request objects.
# Keep both core feeds; use the remaining allowance for liquid FX PRICE items.
_FX_PRIORITY=("EUR/USD","GBP/USD","USD/JPY","USD/CHF","USD/CAD","AUD/USD","NZD/USD","EUR/JPY","GBP/JPY","AUD/JPY")
IG_FX_PRICE_STREAM_SYMBOLS=(
    tuple(dict.fromkeys(_FX_PRIORITY+IG_FOREX_STREAM_SYMBOLS))[:max(0,40-2*len(IG_CORE_STREAM_SYMBOLS))]
    if os.getenv("IG_FOREX_STREAM_ENABLED","true").lower()=="true" else ())
IG_STREAM_SYMBOLS=IG_CORE_STREAM_SYMBOLS+IG_FX_PRICE_STREAM_SYMBOLS
PRICE_FIELDS = ("TIMESTAMP", "BIDPRICE1", "ASKPRICE1", "DLG_FLAG", "DELAY")
CHART_FIELDS = (
    "UTM", "BID_OPEN", "BID_HIGH", "BID_LOW", "BID_CLOSE",
    "OFR_OPEN", "OFR_HIGH", "OFR_LOW", "OFR_CLOSE",
    "CONS_END", "CONS_TICK_COUNT",
)
# Compatibility import for integrations that previously inspected this name.
# It now describes the production PRICE schema; MARKET fields are not used.
STREAM_FIELDS = PRICE_FIELDS


class IGSubscriptionRejected(RuntimeError):
    """A server-rejected subscription is not an expired login."""


@dataclass(frozen=True)
class StreamSubscription:
    name: str
    items: tuple[str, ...]
    fields: tuple[str, ...]
    data_adapter: str


@dataclass
class IGStreamHealth:
    price_connected: bool = False
    chart_connected: bool = False
    last_price_at: datetime | None = None
    last_completed_m5_at: datetime | None = None
    last_price_fallback_m5_at: datetime | None = None
    last_bid: float | None = None
    last_offer: float | None = None
    last_mid: float | None = None
    dealing_flag: str = "UNKNOWN"
    delayed_price: bool = True
    delay_status: str = "UNKNOWN"
    price_updates_received: int = 0
    chart_updates_received: int = 0
    timestamp_source: str = "UNAVAILABLE"
    last_price_received_at: datetime | None = None
    unknown_status_since: datetime | None = None


@dataclass
class _OpenM5:
    boundary: datetime
    open: float
    high: float
    low: float
    close: float
    last_tick_at: datetime
    last_tick_key: tuple[datetime, float, float]


class IGM5CandleBuilder:
    """Legacy tick builder retained for compatibility tests, not production ingestion."""

    def __init__(self, store: CommodityCandleStore) -> None:
        self.store = store
        self._lock = threading.RLock()
        self._open: dict[str, _OpenM5] = {}
        self.invalid_ticks = 0
        self.duplicate_ticks = 0
        self.out_of_order_ticks = 0
        self.future_ticks = 0

    def on_tick(
        self, symbol: str, bid: object, offer: object,
        timestamp: datetime, *, received_at: datetime | None = None,
        persist: bool = True,
    ) -> Candle | None:
        received_at = (received_at or datetime.now(UTC)).astimezone(UTC)
        timestamp = _utc(timestamp)
        bid_value, offer_value = _number(bid), _number(offer)
        if (
            bid_value is None or offer_value is None or bid_value <= 0
            or offer_value <= 0 or offer_value < bid_value
        ):
            self.invalid_ticks += 1
            return None
        future_tolerance = max(0, int(os.getenv("IG_STREAM_FUTURE_TOLERANCE_SEC", "5")))
        if timestamp > received_at + timedelta(seconds=future_tolerance):
            self.future_ticks += 1
            return None
        midpoint = (bid_value + offer_value) / 2.0
        boundary = timestamp.replace(
            minute=timestamp.minute - timestamp.minute % 5,
            second=0, microsecond=0,
        )
        key = (timestamp, bid_value, offer_value)
        completed = None
        with self._lock:
            current = self._open.get(symbol)
            if current is None:
                self._open[symbol] = _OpenM5(
                    boundary, midpoint, midpoint, midpoint, midpoint, timestamp, key,
                )
                return None
            if key == current.last_tick_key:
                self.duplicate_ticks += 1
                return None
            if boundary < current.boundary or timestamp < current.last_tick_at:
                self.out_of_order_ticks += 1
                return None
            if boundary == current.boundary:
                current.high = max(current.high, midpoint)
                current.low = min(current.low, midpoint)
                current.close = midpoint
                current.last_tick_at = timestamp
                current.last_tick_key = key
                return None
            completed = Candle(
                current.boundary, current.open, current.high, current.low, current.close,
            )
            self._open[symbol] = _OpenM5(
                boundary, midpoint, midpoint, midpoint, midpoint, timestamp, key,
            )
        if persist:
            self.store.upsert(symbol, Timeframe.M5, (completed,), source="IG_STREAM", completed=True)
            self._promote(symbol, received_at)
        return completed

    def discard(self, symbol: str) -> None:
        with self._lock:
            self._open.pop(symbol,None)

    def open_candle(self, symbol: str) -> Candle | None:
        """Expose state for diagnostics only; analyzers never call this method."""
        with self._lock:
            current = self._open.get(symbol)
            if current is None:
                return None
            return Candle(current.boundary, current.open, current.high, current.low, current.close)

    def _promote(self, symbol: str, now: datetime) -> None:
        m5 = self.store.completed_candles(symbol, Timeframe.M5, 300)
        for target in (Timeframe.M15, Timeframe.H1):
            promoted = aggregate_complete_candles(m5, Timeframe.M5, target, now=now)
            if promoted:
                self.store.upsert(symbol, target, (promoted[-1],), source="IG_STREAM")
        h1 = self.store.completed_candles(symbol, Timeframe.H1, 8)
        promoted_h4 = aggregate_complete_candles(
            h1, Timeframe.H1, Timeframe.H4, now=now,
        )
        if promoted_h4:
            self.store.upsert(symbol, Timeframe.H4, (promoted_h4[-1],), source="IG_STREAM")


class IGChartM5CandleBuilder:
    """Persist only completed IG CHART consolidations as canonical midpoint M5 bars."""

    def __init__(self, store: CommodityCandleStore) -> None:
        self.store = store
        self.invalid_updates = 0
        self.incomplete_updates = 0
        self.completed_updates = 0
        self._accepted_evidence = {}

    def on_update(
        self, symbol: str, values: Mapping[str, object], *,
        received_at: datetime | None = None,
    ) -> Candle | None:
        received_at = (received_at or datetime.now(UTC)).astimezone(UTC)
        if not _consolidation_complete(values.get("CONS_END")):
            self.incomplete_updates += 1
            return None
        raw_utm = _epoch_millis(values.get("UTM"))
        open_stamped = ("_observed_chart_open_utm" in values
                        and values["_observed_chart_open_utm"] == values.get("UTM"))
        timestamp = raw_utm if open_stamped else completed_m5_open_boundary(values.get("UTM"))
        if raw_utm is None or timestamp is None:
            self.invalid_updates += 1
            self._log_timestamp_reject(symbol, values.get("UTM"), None, "INVALID_UTM")
            return None
        future_tolerance = max(0, int(os.getenv("IG_STREAM_FUTURE_TOLERANCE_SEC", "5")))
        tolerance = timedelta(seconds=future_tolerance)
        if raw_utm > received_at + tolerance:
            self.invalid_updates += 1
            self._log_timestamp_reject(symbol, raw_utm, timestamp, "FUTURE_UTM")
            return None
        if timestamp + timedelta(minutes=5) > received_at + tolerance:
            self.invalid_updates += 1
            self._log_timestamp_reject(
                symbol, raw_utm, timestamp, "COMPLETED_BOUNDARY_AHEAD_OF_RECEIVE_TIME",
            )
            return None
        offset = raw_utm - timestamp
        if (open_stamped and (offset != timedelta(0) or timestamp.second or timestamp.microsecond or timestamp.minute % 5)
                or not open_stamped and not timedelta(0) < offset <= timedelta(minutes=5)):
            self.invalid_updates += 1
            self._log_timestamp_reject(symbol, raw_utm, timestamp, "UNEXPECTED_UTM_OFFSET")
            return None
        bid = tuple(_number(values.get(f"BID_{field}")) for field in ("OPEN", "HIGH", "LOW", "CLOSE"))
        offer = tuple(_number(values.get(f"OFR_{field}")) for field in ("OPEN", "HIGH", "LOW", "CLOSE"))
        if not _valid_ohlc_side(bid) or not _valid_ohlc_side(offer):
            self.invalid_updates += 1
            return None
        if any(ask < bid_value for bid_value, ask in zip(bid, offer)):
            self.invalid_updates += 1
            return None
        midpoint = tuple((bid_value + ask) / 2.0 for bid_value, ask in zip(bid, offer))
        if not _valid_ohlc_side(midpoint):
            self.invalid_updates += 1
            return None
        candle = Candle(timestamp, midpoint[0], midpoint[1], midpoint[2], midpoint[3])
        self.store.upsert(symbol, Timeframe.M5, (candle,), source="IG_STREAM", completed=True)
        self.completed_updates += 1
        if self._accepted_evidence.get(symbol,0) < 3:
            self._accepted_evidence[symbol] = self._accepted_evidence.get(symbol,0)+1
            LOG.info("IG_CHART_CANDLE_ACCEPTED | symbol=%s | candle_at=%s | raw_utm=%s | basis=%s | received_at=%s | ohlc=%s",
                symbol,timestamp.isoformat(),raw_utm.isoformat(),
                "OBSERVED_FORMING_OPEN" if open_stamped else "END_UPDATE_TIME",
                received_at.isoformat(),midpoint)
        self._promote(symbol, received_at)
        return candle

    @staticmethod
    def _log_timestamp_reject(
        symbol: str, raw_utm: object, normalized_open: datetime | None, reason: str,
    ) -> None:
        LOG.warning(
            "IG_CHART_TIMESTAMP_REJECT | symbol=%s | raw_utm=%s | normalized_open=%s | reason=%s",
            symbol,
            raw_utm.isoformat() if isinstance(raw_utm, datetime) else raw_utm,
            normalized_open.isoformat() if normalized_open is not None else "unavailable",
            reason,
        )

    def _promote(self, symbol: str, now: datetime) -> None:
        m5 = self.store.completed_candles(symbol, Timeframe.M5, 300)
        for target in (Timeframe.M15, Timeframe.H1):
            promoted = aggregate_complete_candles(m5, Timeframe.M5, target, now=now)
            if promoted:
                self.store.upsert(symbol, target, (promoted[-1],), source="IG_STREAM")
        h1 = self.store.completed_candles(symbol, Timeframe.H1, 8)
        promoted_h4 = aggregate_complete_candles(
            h1, Timeframe.H1, Timeframe.H4, now=now,
        )
        if promoted_h4:
            self.store.upsert(symbol, Timeframe.H4, (promoted_h4[-1],), source="IG_STREAM")


class IGStreamingManager:
    """Own one reconnecting Lightstreamer connection outside the scan loop."""

    def __init__(
        self, provider, store: CommodityCandleStore, *,
        transport_factory: Callable[..., object] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self.provider = provider
        self.store = store
        # Kept only as a compatibility surface. Production M5 data is written
        # exclusively by the consolidated CHART builder below.
        self.builder = IGM5CandleBuilder(store)
        self.chart_builder = IGChartM5CandleBuilder(store)
        self._transport_factory = transport_factory or LightstreamerSDKConnection
        self._sleep = sleep
        self._jitter = jitter
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._connection = None
        self._lock = threading.RLock()
        self._health = {symbol: IGStreamHealth() for symbol in IG_STREAM_SYMBOLS}
        self._epic_to_symbol: dict[str, str] = {}
        self._subscribed_epics: set[str] = set()
        self._reference_rejection_logs: set[tuple[str, str]] = set()
        self.reconnects = 0
        self._connected_at = None
        self._last_subscription_recovery_at = None
        self.subscription_recoveries = 0
        self._forex_stream_disabled = False

    @property
    def enabled(self) -> bool:
        return os.getenv("IG_STREAM_ENABLED", "true").strip().lower() == "true"

    def start(self) -> bool:
        if not self.enabled or self._thread is not None and self._thread.is_alive():
            return bool(self._thread and self._thread.is_alive())
        if not self.provider.configured:
            return False
        if (
            not self.provider.authenticate()
            or not self.provider.lightstreamer_endpoint
            or not self.provider.account_id
            or not self.provider.streaming_password
        ):
            LOG.warning(
                "IG_STREAM_DISCONNECTED | reason=STREAM_SESSION_METADATA_UNAVAILABLE",
            )
            return False
        LOG.info("IG_STREAM_STARTING")
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="ig-lightstreamer", daemon=True)
        self._thread.start()
        return True

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        connection = self._connection
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, timeout))

    def handle_update(
        self, epic: str, values: Mapping[str, object],
        *, received_at: datetime | None = None,
    ) -> Candle | None:
        """Compatibility alias for PRICE updates; it never creates candles."""
        self.handle_price_update(epic, values, received_at=received_at)
        return None

    def handle_price_update(
        self, epic: str, values: Mapping[str, object],
        *, received_at: datetime | None = None,
    ) -> None:
        received_at = (received_at or datetime.now(UTC)).astimezone(UTC)
        symbol = self._epic_to_symbol.get(epic)
        if symbol is None:
            return
        bid = _number(values.get("BIDPRICE1"))
        offer = _number(values.get("ASKPRICE1"))
        timestamp = _epoch_millis(values.get("TIMESTAMP"))
        timestamp_source = "IG_TIMESTAMP_EPOCH_MS"
        dealing_flag = normalize_dlg_flag(values.get("DLG_FLAG"))
        delayed_price = _delayed_price(values.get("DELAY"))
        delay_status = _delay_status(values.get("DELAY"))
        with self._lock:
            state = self._health[symbol]
            status_changed = (
                state.dealing_flag != dealing_flag
                or state.delayed_price != delayed_price
                or state.delay_status != delay_status
            )
            if state.delay_status != delay_status:
                state.last_bid = state.last_offer = state.last_mid = None
                self.builder.discard(symbol)
            state.price_connected = True
            state.dealing_flag = dealing_flag
            state.delayed_price = delayed_price
            state.delay_status = delay_status
            state.price_updates_received += 1
            state.last_price_received_at = received_at
            if dealing_flag == "UNKNOWN":
                if state.unknown_status_since is None:
                    state.unknown_status_since=received_at
            else:
                state.unknown_status_since=None
            if not delayed_price:
                self._reference_rejection_logs.discard((symbol, "DELAYED_PRICE"))
            if is_dlg_new_entry_allowed(dealing_flag):
                self._reference_rejection_logs.discard((symbol, "DEALING_NOT_ALLOWED"))
        if status_changed and dealing_flag=="UNKNOWN":
            LOG.warning("IG_PRICE_STATUS_LOST | symbol=%s | field_present=%s | value_missing=%s | "
                        "action=FAIL_CLOSED_AND_RECOVER_SUBSCRIPTIONS",
                        symbol,"DLG_FLAG" in values,values.get("DLG_FLAG") in (None,""))
        if status_changed:
            LOG.info(
                "IG_DEALING_STATUS | symbol=%s | dlg_flag=%s | market_active=%s | "
                "new_entry_allowed=%s | delayed_price=%s | delay_status=%s",
                symbol, dealing_flag,
                str(is_dlg_market_active(dealing_flag)).lower(),
                str(is_dlg_new_entry_allowed(dealing_flag)).lower(),
                str(delayed_price).lower(), delay_status,
            )
        if bid is None or offer is None or bid <= 0 or offer <= 0 or offer < bid:
            self.builder.invalid_ticks += 1
            return
        if timestamp is None:
            self.builder.invalid_ticks += 1
            return
        future_tolerance = max(0, int(os.getenv("IG_STREAM_FUTURE_TOLERANCE_SEC", "5")))
        if timestamp > received_at + timedelta(seconds=future_tolerance):
            self.builder.future_ticks += 1
            return
        with self._lock:
            state = self._health[symbol]
            if state.last_price_at is not None and timestamp < state.last_price_at:
                self.builder.out_of_order_ticks += 1
                return
            state.last_price_at = timestamp
            state.last_bid = bid
            state.last_offer = offer
            state.last_mid = (bid + offer) / 2.0
            state.timestamp_source = timestamp_source
            last_chart_m5 = state.last_completed_m5_at

        # Production CHART is the preferred M5 source.  If that stream is
        # connected but its last completed candle has gone stale, keep a
        # fail-safe M5 builder alive from the independent real PRICE ticks.
        # No candles are fabricated: a fallback candle exists only when real
        # bid/offer updates were observed, and normal execution/session gates
        # still decide whether a new trade is allowed.  A later CHART candle
        # for the same timestamp overwrites this less-complete IG_STREAM row.
        if delay_status != "REALTIME":
            self.builder.discard(symbol)
            return
        completed = self.builder.on_tick(
            symbol, bid, offer, timestamp, received_at=received_at, persist=False,
        )
        fallback_after = max(300, int(os.getenv(
            "IG_CHART_PRICE_TICK_FALLBACK_AFTER_SEC", "300",
        )))
        chart_stale = (
            last_chart_m5 is None
            or (received_at - (last_chart_m5 + timedelta(minutes=5))).total_seconds()
            > fallback_after
        )
        if (
            os.getenv("IG_PRICE_TICK_M5_FALLBACK", "true").lower() == "true"
            and chart_stale
            and is_dlg_market_active(dealing_flag)
        ):
            if completed is not None:
                self.store.upsert(symbol, Timeframe.M5, (completed,), source="IG_STREAM", completed=True)
                self.builder._promote(symbol, received_at)
                with self._lock:
                    state = self._health[symbol]
                    if (
                        state.last_price_fallback_m5_at is None
                        or completed.timestamp > state.last_price_fallback_m5_at
                    ):
                        state.last_price_fallback_m5_at = completed.timestamp
                LOG.info(
                    "IG_PRICE_TICK_M5_FALLBACK | symbol=%s | candle=%s | "
                    "dealing_flag=%s | delayed_price=%s | result=PERSISTED",
                    symbol, completed.timestamp.isoformat(), dealing_flag,
                    str(delayed_price).lower(),
                )

    def handle_chart_update(
        self, epic: str, values: Mapping[str, object],
        *, received_at: datetime | None = None,
    ) -> Candle | None:
        received_at = (received_at or datetime.now(UTC)).astimezone(UTC)
        symbol = self._epic_to_symbol.get(epic)
        if symbol is None:
            return None
        completed = self.chart_builder.on_update(symbol, values, received_at=received_at)
        with self._lock:
            state = self._health[symbol]
            state.chart_connected = True
            state.chart_updates_received += 1
            if completed is not None:
                state.last_completed_m5_at = completed.timestamp
        return completed

    def reference(self, symbol: str, *, now: datetime | None = None) -> Mapping[str, object] | None:
        now = (now or datetime.now(UTC)).astimezone(UTC)
        maximum_age = max(1, int(os.getenv("IG_STREAM_REFERENCE_MAX_AGE_SEC", "30")))
        with self._lock:
            state = self._health.get(symbol)
            if state is None or state.last_price_at is None or state.last_mid is None:
                return None
            if not state.price_connected:
                return None
            if state.delayed_price:
                self._log_reference_rejected(symbol, "DELAYED_PRICE")
                return None
            if not is_dlg_new_entry_allowed(state.dealing_flag):
                self._log_reference_rejected(symbol, "DEALING_NOT_ALLOWED")
                return None
            age = max(0.0, (now - state.last_price_at).total_seconds())
            if age > maximum_age:
                return None
            return {
                "bid": state.last_bid, "offer": state.last_offer,
                "mid": state.last_mid, "timestamp": state.last_price_at,
                "age_seconds": round(age, 3), "market_state": state.dealing_flag,
                "dealing_flag": state.dealing_flag,
                "delayed_price": state.delayed_price,
                "delay_status": state.delay_status,
                "new_entry_allowed": True,
                "timestamp_source": state.timestamp_source,
            }

    def paper_quote(self, symbol: str, *, now: datetime | None = None):
        """Read raw observed PRICE evidence; never grants execution authority."""
        with self._lock:
            state=self._health.get(symbol)
            if state is None or not state.price_connected:
                return None
            return dict(bid=state.last_bid,offer=state.last_offer,
                        timestamp=state.last_price_at,provider='ig_price_stream',
                        delay_status=state.delay_status,delayed_price=state.delayed_price,
                        new_entry_allowed=is_dlg_new_entry_allowed(state.dealing_flag),
                        timestamp_source=state.timestamp_source)

    def delayed_manual_reference(
        self, symbol: str, *, now: datetime | None = None,
    ) -> Mapping[str, object] | None:
        """Return a fresh IG delayed PRICE-stream reference for manual verification.

        This deliberately does *not* pretend the delayed quote is executable/live.
        It is only used when the REST quote endpoint is temporarily unavailable
        after a setup has already passed deterministic + AI review.
        """
        now = (now or datetime.now(UTC)).astimezone(UTC)
        try:
            maximum_age = max(1.0, float(os.getenv(
                "IG_DELAYED_INDEX_STREAM_MAX_AGE_SEC", "15",
            )))
        except ValueError:
            maximum_age = 15.0
        with self._lock:
            state = self._health.get(symbol)
            if state is None or state.last_price_at is None or state.last_mid is None:
                return None
            if not state.price_connected or state.delayed_price is not True:
                return None
            if not is_dlg_new_entry_allowed(state.dealing_flag):
                return None
            age = max(0.0, (now - state.last_price_at).total_seconds())
            if age > maximum_age:
                return None
            return {
                "bid": state.last_bid, "offer": state.last_offer,
                "mid": state.last_mid, "timestamp": state.last_price_at,
                "age_seconds": round(age, 3),
                "dealing_flag": state.dealing_flag,
                "delayed_price": True, "new_entry_allowed": True,
                "timestamp_source": state.timestamp_source,
            }

    def _log_reference_rejected(self, symbol: str, reason: str) -> None:
        key = (symbol, reason)
        if key in self._reference_rejection_logs:
            return
        self._reference_rejection_logs.add(key)
        LOG.info("IG_REFERENCE_REJECTED | symbol=%s | reason=%s", symbol, reason)

    def dealing_status(self, symbol: str) -> Mapping[str, object] | None:
        with self._lock:
            state = self._health.get(symbol)
            if state is None:
                return None
            return {
                "dealing_flag": state.dealing_flag,
                "price_connected": state.price_connected,
                "market_active": is_dlg_market_active(state.dealing_flag),
                "new_entry_allowed": is_dlg_new_entry_allowed(state.dealing_flag),
                "delayed_price": state.delayed_price,
                "delay_status": state.delay_status,
            }

    def statuses(self, *, now: datetime | None = None) -> tuple[Mapping[str, object], ...]:
        now = (now or datetime.now(UTC)).astimezone(UTC)
        with self._lock:
            return tuple({
                "symbol": symbol,
                "price_connected": state.price_connected,
                "chart_connected": state.chart_connected,
                "last_price_age_seconds": (
                    round(max(0.0, (now - state.last_price_at).total_seconds()), 3)
                    if state.last_price_at else None
                ),
                "last_completed_m5_age_seconds": (
                    round(max(0.0, (
                        now - (max(
                            item for item in (
                                state.last_completed_m5_at, state.last_price_fallback_m5_at,
                            ) if item is not None
                        ) + timedelta(minutes=5))
                    ).total_seconds()), 3)
                    if (state.last_completed_m5_at or state.last_price_fallback_m5_at) else None
                ),
                "bid_available": state.last_bid is not None,
                "offer_available": state.last_offer is not None,
                "dealing_flag": state.dealing_flag,
                "market_active": is_dlg_market_active(state.dealing_flag),
                "new_entry_allowed": is_dlg_new_entry_allowed(state.dealing_flag),
                "delayed_price": state.delayed_price,
                "delay_status": state.delay_status,
                "price_updates_received": state.price_updates_received,
                "chart_updates_received": state.chart_updates_received,
                # Legacy keys remain diagnostic aliases only.
                "connected": state.price_connected and state.chart_connected,
                "last_tick_age_seconds": (
                    round(max(0.0, (now - state.last_price_at).total_seconds()), 3)
                    if state.last_price_at else None
                ),
                "market_state": state.dealing_flag,
                "ticks_received": state.price_updates_received,
                "timestamp_source": state.timestamp_source,
            } for symbol, state in self._health.items())

    def summary(self, *, now: datetime | None = None) -> Mapping[str, object]:
        statuses = self.statuses(now=now)
        stale_after = max(1, int(os.getenv("IG_STREAM_STALE_SEC", "60")))
        return {
            "subscriptions": len(self._subscribed_epics) * 2,
            "price_subscriptions": len(self._subscribed_epics),
            "chart_subscriptions": len(self._subscribed_epics),
            "connected": sum(bool(item["price_connected"] and item["chart_connected"]) for item in statuses),
            "ticks_received": sum(int(item["price_updates_received"]) for item in statuses),
            "chart_updates": sum(int(item["chart_updates_received"]) for item in statuses),
            "reconnects": self.reconnects,
            "stale_symbols": sum(
                item["last_completed_m5_age_seconds"] is None
                or float(item["last_completed_m5_age_seconds"]) > max(600, stale_after)
                for item in statuses
            ),
        }

    def _run(self) -> None:
        attempt = 0
        force_reauthentication = False
        while not self._stop.is_set():
            try:
                authenticated = self.provider.authenticate(force=force_reauthentication)
                if force_reauthentication:
                    LOG.info(
                        "IG_STREAM_REAUTH | attempt=%s | success=%s",
                        max(1, attempt), str(bool(authenticated)).lower(),
                    )
                force_reauthentication = False
                if not authenticated:
                    raise RuntimeError("IG_AUTH_UNAVAILABLE")
                markets = []
                for symbol in IG_STREAM_SYMBOLS:
                    if self._forex_stream_disabled and symbol in IG_FOREX_STREAM_SYMBOLS:continue
                    market = self.provider.discover_market(symbol)
                    if market is not None:
                        markets.append(market)
                if not markets:
                    raise RuntimeError("IG_MARKET_DISCOVERY_UNAVAILABLE")
                endpoint = self.provider.lightstreamer_endpoint
                account_id = self.provider.account_id
                password = self.provider.streaming_password
                if not endpoint or not account_id or not password:
                    raise RuntimeError("IG_STREAM_SESSION_METADATA_UNAVAILABLE")
                self._epic_to_symbol = {market.ig_epic: market.canonical_symbol for market in markets}
                self._subscribed_epics = set(self._epic_to_symbol)
                ordered_epics = tuple(market.ig_epic for market in markets)
                chart_epics=tuple(m.ig_epic for m in markets if m.canonical_symbol in IG_CORE_STREAM_SYMBOLS)
                LOG.info("IG_STREAM_CHANNEL_BUDGET | scan_universe=48 | price_items=%s | chart_items=%s | total=%s | maximum=40",len(ordered_epics),len(chart_epics),len(ordered_epics)+len(chart_epics))
                subscriptions = (
                    StreamSubscription("PRICE",tuple(f"PRICE:{account_id}:{epic}" for epic in ordered_epics),PRICE_FIELDS,"Pricing"),
                    StreamSubscription("CHART",tuple(f"CHART:{epic}:5MINUTE" for epic in chart_epics),CHART_FIELDS,"DEFAULT"),
                )
                connection = self._transport_factory(
                    endpoint, account_id, password,
                    subscriptions, self._sdk_update, self._connection_status,
                )
                self._connection = connection
                self._connected_at=datetime.now(UTC)
                with self.builder._lock:
                    self.builder._open.clear()
                with self._lock:
                    for state in self._health.values():
                        state.dealing_flag="UNKNOWN"
                        state.delayed_price=True
                        state.delay_status="UNKNOWN"
                        state.unknown_status_since=None
                if hasattr(connection,"maintenance_callback"):
                    connection.maintenance_callback=self.recover_stalled_subscriptions
                connection.start()
                LOG.info("IG_STREAM_CONNECTED")
                for market in markets:
                    LOG.info(
                        "IG_STREAM_SUBSCRIBED | symbol=%s | epic=%s | streams=PRICE,CHART_5MINUTE",
                        market.canonical_symbol, market.ig_epic,
                    )
                attempt = 0
                connection.wait(self._stop)
                if self._stop.is_set():
                    break
                raise RuntimeError("IG_STREAM_DISCONNECTED")
            except Exception as exc:
                with self._lock:
                    for state in self._health.values():
                        state.price_connected = False
                        state.chart_connected = False
                LOG.warning("IG_STREAM_DISCONNECTED | reason=%s", type(exc).__name__)
                if self._stop.is_set():
                    break
                attempt += 1
                self.reconnects += 1
                rejected=isinstance(exc,IGSubscriptionRejected)
                force_reauthentication = not rejected
                if rejected and not self._forex_stream_disabled:
                    self._forex_stream_disabled=True
                    LOG.warning("IG_STREAM_FOREX_FALLBACK | reason=SERVER_REJECTED_SUBSCRIPTION | action=KEEP_CORE_STREAM_AND_BOUNDED_REST | live_allowed=false")
                base = min(30.0, float(2 ** min(attempt - 1, 5)))
                delay = 60.0 if rejected else min(30.0, base + self._jitter())
                self._sleep_interruptibly(delay)
            finally:
                connection = self._connection
                self._connection = None
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:
                        pass

    def recover_stalled_subscriptions(self,*,now=None):
        """Refresh stale items on the same authenticated session, with a cooldown."""
        now=(now or datetime.now(UTC)).astimezone(UTC)
        connection=self._connection
        refresh=getattr(connection,"refresh_subscriptions",None)
        if not callable(refresh) or self._connected_at is None:return False
        if self._last_subscription_recovery_at is not None and (now-self._last_subscription_recovery_at).total_seconds()<600:
            return False
        elapsed=(now-self._connected_at).total_seconds()
        stale=[]
        with self._lock:
            for symbol,state in self._health.items():
                if state.last_price_received_at is None or not 0<=(now-state.last_price_received_at).total_seconds()<=120:
                    continue
                status_lost=(state.unknown_status_since is not None
                    and (now-state.unknown_status_since).total_seconds()>=60)
                last=max((v for v in (state.last_completed_m5_at,state.last_price_fallback_m5_at) if v is not None),default=None)
                candles_stalled=(elapsed>=660 and is_dlg_market_active(state.dealing_flag)
                    and (last is None or (now-last-timedelta(minutes=5)).total_seconds()>600))
                if status_lost or candles_stalled:stale.append(symbol)
            if not stale:return False
            self._last_subscription_recovery_at=now
            for state in self._health.values():
                state.price_connected=False;state.chart_connected=False
                state.dealing_flag="UNKNOWN";state.delayed_price=True
                state.delay_status="UNKNOWN";state.unknown_status_since=None
        with self.builder._lock:self.builder._open.clear()
        refresh()
        self.subscription_recoveries+=1
        LOG.warning("IG_STREAM_RECOVERY | symbols=%s | action=RESUBSCRIBE_SAME_SESSION | "
                    "recovery=%s | cooldown_seconds=600 | grants_entry=false",
                    ",".join(stale),self.subscription_recoveries)
        return True

    def _sleep_interruptibly(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not self._stop.is_set() and time.monotonic() < end:
            self._sleep(min(0.25, max(0.0, end - time.monotonic())))

    def _sdk_update(self, item_name: str, values: Mapping[str, object]) -> None:
        if item_name.startswith("PRICE:"):
            parts = item_name.split(":", 2)
            if len(parts) == 3:
                self.handle_price_update(parts[2], values)
            return
        if item_name.startswith("CHART:") and item_name.endswith(":5MINUTE"):
            epic = item_name[len("CHART:"):-len(":5MINUTE")]
            self.handle_chart_update(epic, values)

    def _connection_status(self, connected: bool, reason: str = "") -> None:
        upper_reason = reason.upper()
        with self._lock:
            active=set(self._epic_to_symbol.values())
            for symbol,state in self._health.items():
                if connected and symbol not in active:continue
                if upper_reason.startswith("PRICE_"):
                    state.price_connected = connected
                elif upper_reason.startswith("CHART_"):
                    state.chart_connected = connected
                else:
                    state.price_connected = connected
                    state.chart_connected = connected
        if not connected:
            LOG.warning("IG_STREAM_DISCONNECTED | reason=%s", reason or "CONNECTION_STATUS")


class LightstreamerSDKConnection:
    """Thin lazy wrapper around the official Lightstreamer Python client."""

    def __init__(
        self, endpoint: str, account_id: str, password: str,
        subscriptions: Sequence[StreamSubscription],
        update_callback: Callable[[str, Mapping[str, object]], None],
        status_callback: Callable[[bool, str], None],
    ) -> None:
        self.endpoint = endpoint
        self.account_id = account_id
        self.password = password
        if sum(len(spec.items) for spec in subscriptions)>40:
            raise IGSubscriptionRejected("IG_LOCAL_CHANNEL_BUDGET_EXCEEDED")
        # Split physical SDK requests while retaining the logical PRICE/CHART API.
        self.subscriptions=tuple(StreamSubscription(spec.name,tuple(spec.items[offset:offset+20]),spec.fields,spec.data_adapter)
            for spec in subscriptions for offset in range(0,len(spec.items),20))
        self.update_callback = update_callback
        self.status_callback = status_callback
        self._client = None
        self._subscriptions = []
        self._disconnected = threading.Event()
        self.maintenance_callback = None
        self._make_subscription = None
        self._subscription_error = None

    def start(self) -> None:
        from lightstreamer.client import LightstreamerClient, Subscription

        owner = self

        class ClientListener:
            def onStatusChange(self, status):
                connected = str(status).upper().startswith("CONNECTED")
                owner.status_callback(connected, str(status))
                if str(status).upper().startswith("DISCONNECTED"):
                    owner._disconnected.set()

            def onServerError(self, errorCode, errorMessage):
                owner.status_callback(False, f"SERVER_ERROR_{errorCode}")
                owner._disconnected.set()

        class SubscriptionListener:
            def __init__(self, spec: StreamSubscription):
                self.spec = spec
                self.chart_events = {}
                self.forming_times = {}

            def onItemUpdate(self, update):
                if self.spec.name == "CHART":
                    item = str(update.getItemName())
                    # MERGE getValue includes retained fields. A retained 1 is
                    # not another close event; snapshots are current state,
                    # not an observed consolidation transition.
                    reason = chart_completion_event(update)
                    count = self.chart_events.get(item, 0)
                    if count < 4 and _consolidation_complete(update.getValue("CONS_END")):
                        self.chart_events[item] = count + 1
                        LOG.info("IG_CHART_EVENT | item=%s | utm=%s | snapshot=%s | end_changed=%s | result=%s",
                            item, update.getValue("UTM"), update.isSnapshot(),
                            update.isValueChanged("CONS_END"), reason)
                    values = chart_event_payload(update,self.spec.fields,self.forming_times)
                    if values is None:
                        return
                else:
                    values = {field: update.getValue(field) for field in self.spec.fields}
                owner.update_callback(str(update.getItemName()), values)

            def onSubscriptionError(self, code, message):
                from .ig_provider import _safe_diagnostic
                secrets=(owner.account_id,owner.password,owner.endpoint,*owner.password.split("|"))
                LOG.warning("IG_SDK_SUBSCRIPTION_REJECTED | stream=%s | code=%s | detail=%s",
                            self.spec.name,code,_safe_diagnostic(str(message),secrets)[:180])
                owner._subscription_error=code
                owner.status_callback(False, f"{self.spec.name}_SUBSCRIPTION_ERROR_{code}")
                owner._disconnected.set()

            def onSubscription(self):
                LOG.info('IG_SDK_SUBSCRIPTION_ACK | stream=%s | items=%s',self.spec.name,len(self.spec.items))
                owner.status_callback(True, f"{self.spec.name}_SUBSCRIBED")

        client = LightstreamerClient(self.endpoint, None)
        client.connectionDetails.setUser(self.account_id)
        client.connectionDetails.setPassword(self.password)
        client.addListener(ClientListener())
        self._client=client
        def make_subscription(spec):
            subscription = Subscription("MERGE", list(spec.items), list(spec.fields))
            subscription.setDataAdapter(spec.data_adapter)
            subscription.addListener(SubscriptionListener(spec))
            client.subscribe(subscription)
            return subscription
        self._make_subscription=make_subscription
        self._subscriptions=[make_subscription(spec) for spec in self.subscriptions]
        client.connect()

    def wait(self, stop_event: threading.Event) -> None:
        next_check=0.0
        while not stop_event.is_set() and not self._disconnected.wait(0.5):
            if time.monotonic()>=next_check:
                next_check=time.monotonic()+5
                if self.maintenance_callback is not None:
                    self.maintenance_callback()

        if self._subscription_error is not None:
            raise IGSubscriptionRejected("IG_SUBSCRIPTION_REJECTED")

    def refresh_subscriptions(self):
        """Request new provider snapshots without opening/authenticating a session."""
        if self._client is None or self._make_subscription is None:return
        old=tuple(self._subscriptions)
        self._subscriptions=[]
        for subscription in old:self._client.unsubscribe(subscription)
        self._subscriptions=[self._make_subscription(spec) for spec in self.subscriptions]

    def close(self) -> None:
        client = self._client
        if client is None:
            return
        try:
            for subscription in self._subscriptions:
                client.unsubscribe(subscription)
        finally:
            client.disconnect()
            self._disconnected.set()


def _stream_timestamp(
    values: Mapping[str, object], received_at: datetime,
) -> tuple[datetime, str]:
    for field in ("UPDATE_TIME_UTC", "UPDATE_TIME"):
        value = values.get(field)
        if not value:
            continue
        text = str(value).strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
            return _utc(parsed), f"IG_{field}"
        except ValueError:
            pass
        for pattern in ("%H:%M:%S", "%H:%M"):
            try:
                clock = datetime.strptime(text, pattern).time()
                # IG documents MARKET:UPDATE_TIME as UK local time (GMT/BST),
                # not UTC.  Resolve the London date/offset before normalizing.
                london = ZoneInfo("Europe/London")
                received_london = received_at.astimezone(london)
                candidate_local = datetime.combine(
                    received_london.date(), clock, tzinfo=london,
                )
                candidate = candidate_local.astimezone(UTC)
                if candidate > received_at + timedelta(hours=12):
                    candidate = (candidate_local - timedelta(days=1)).astimezone(UTC)
                return candidate, f"IG_{field}_UK_LOCAL"
            except ValueError:
                continue
    return received_at, "LOCAL_RECEIVE_TIME"


def _epoch_millis(value: object) -> datetime | None:
    try:
        milliseconds = int(str(value).strip())
        if milliseconds <= 0:
            return None
        return datetime.fromtimestamp(milliseconds / 1000.0, tz=UTC)
    except (OSError, OverflowError, TypeError, ValueError):
        return None


def chart_event_payload(update,fields,forming_times):
    """Preserve a timestamp observed while this same candle was still forming.

    Production CHART items retain the candle-open UTM through CONS_END=1.
    End/update-stamped adapters remain supported when UTM advances at close.
    No inference from receipt time, price similarity or a delayed snapshot.
    """
    item=str(update.getItemName())
    utm=update.getValue("UTM")
    reason=chart_completion_event(update)
    if not _consolidation_complete(update.getValue("CONS_END")):
        forming_times[item]=utm
        return None
    if reason != "NEW_COMPLETION":
        return None
    values={field:update.getValue(field) for field in fields}
    previous=forming_times.pop(item,None)
    stamp=_epoch_millis(utm)
    aligned=(stamp is not None and not stamp.second and not stamp.microsecond and stamp.minute%5==0)
    if aligned and previous==utm:
        values["_observed_chart_open_utm"]=utm
    return values


def chart_completion_event(update):
    """Classify an SDK event before losing its MERGE change/snapshot evidence."""
    if update.isSnapshot():
        return "SNAPSHOT_STATE"
    if not _consolidation_complete(update.getValue("CONS_END")):
        return "FORMING_CANDLE"
    if not update.isValueChanged("CONS_END"):
        return "RETAINED_COMPLETION_FLAG"
    return "NEW_COMPLETION"


def completed_m5_open_boundary(value: object) -> datetime | None:
    """Map a completed CHART update time to its canonical M5 open boundary."""
    try:
        milliseconds = int(str(value).strip())
        if milliseconds <= 0:
            return None
        boundary_ms = ((milliseconds - 1) // 300_000) * 300_000
        return datetime.fromtimestamp(boundary_ms / 1000.0, tz=UTC)
    except (OSError, OverflowError, TypeError, ValueError):
        return None


_OFFICIAL_DLG_FLAGS = frozenset({
    "CLOSED", "CALL", "DEAL", "EDIT", "CLOSINGSONLY", "DEALNOEDIT",
    "AUCTION", "AUCTIONNOEDIT", "SUSPEND",
})
_DLG_ACTIVE_FLAGS = frozenset({
    "DEAL", "DEALNOEDIT", "EDIT", "CLOSINGSONLY", "AUCTION", "AUCTIONNOEDIT",
})
_DLG_NEW_ENTRY_FLAGS = frozenset({"DEAL", "DEALNOEDIT"})


def normalize_dlg_flag(value: object) -> str:
    compact = "".join(character for character in str(value or "").upper() if character.isalnum())
    return compact if compact in _OFFICIAL_DLG_FLAGS else "UNKNOWN"


def is_dlg_market_active(value: object) -> bool:
    return normalize_dlg_flag(value) in _DLG_ACTIVE_FLAGS


def is_dlg_new_entry_allowed(value: object) -> bool:
    return normalize_dlg_flag(value) in _DLG_NEW_ENTRY_FLAGS


def _delay_status(value: object) -> str:
    normalized = str(value).strip().casefold()
    if normalized in {"0", "false", "no"}:
        return "REALTIME"
    if normalized in {"1", "true", "yes"}:
        return "DELAYED"
    try:
        seconds = float(normalized)
        if seconds > 0:
            return "DELAYED"
    except (TypeError, ValueError):
        pass
    return "UNKNOWN"


def _delayed_price(value: object) -> bool:
    normalized = str(value).strip().casefold()
    if normalized in {"0", "false", "no"}:
        return False
    # Missing, malformed and explicit delayed values all fail closed.
    return True


def _consolidation_complete(value: object) -> bool:
    return str(value).strip().casefold() in {"1", "true"}


def _valid_ohlc_side(values: Sequence[float | None]) -> bool:
    if len(values) != 4 or any(value is None or value <= 0 for value in values):
        return False
    open_price, high, low, close = values
    return high >= max(open_price, close) and low <= min(open_price, close) and high >= low


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _number(value: object) -> float | None:
    try:
        return float(value) if value is not None and str(value).strip() else None
    except (TypeError, ValueError):
        return None



