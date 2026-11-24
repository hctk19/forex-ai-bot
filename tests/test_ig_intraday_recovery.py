"""Live-data recovery must fetch real closes and never turn UNKNOWN into DEAL."""
from contextlib import closing
from datetime import UTC,datetime,timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch
import json,os,sqlite3,sys,tempfile,unittest
from market_analyst.models import Candle,Timeframe
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.ig_streaming import IGStreamingManager,LightstreamerSDKConnection,StreamSubscription,PRICE_FIELDS,CHART_FIELDS
from market_analyst.ig_provider import IGMarketDataProvider,IGMarket,IGUnavailable

NOW=datetime(2026,11,24,19,45,tzinfo=UTC)
def row(at):
    return dict(snapshotTimeUTC=at.isoformat(),openPrice=dict(bid=100,ask=102),
        highPrice=dict(bid=102,ask=104),lowPrice=dict(bid=99,ask=101),
        closePrice=dict(bid=101,ask=103))
def quote(at,status="DEAL"):
    return dict(TIMESTAMP=int(at.timestamp()*1000),BIDPRICE1="101",ASKPRICE1="103",
                DLG_FLAG=status,DELAY="0")

class StreamRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.store=CommodityCandleStore(database_url="",sqlite_path=Path(self.tmp.name)/"candles.db")
        self.m=IGStreamingManager(NS(configured=False),self.store)
        self.m._epic_to_symbol={"gold":"XAU/USD"}
        self.m._connected_at=NOW-timedelta(minutes=15)
        self.conn=NS(refresh_subscriptions=Mock())
        self.m._connection=self.conn
    def test_unknown_status_recovers_subscription_but_never_grants_entry(self):
        self.m.handle_price_update("gold",quote(NOW-timedelta(seconds=70),None),received_at=NOW-timedelta(seconds=70))
        self.m.handle_price_update("gold",quote(NOW,None),received_at=NOW)
        self.assertTrue(self.m.recover_stalled_subscriptions(now=NOW))
        self.conn.refresh_subscriptions.assert_called_once()
        self.assertIsNone(self.m.reference("XAU/USD",now=NOW))
        self.assertEqual(self.m.dealing_status("XAU/USD")["dealing_flag"],"UNKNOWN")
        self.assertEqual(self.m.subscription_recoveries,1)
    def test_recovery_has_ten_minute_cooldown(self):
        state=self.m._health["XAU/USD"];state.last_price_received_at=NOW
        state.unknown_status_since=NOW-timedelta(seconds=70)
        self.m.recover_stalled_subscriptions(now=NOW)
        state.last_price_received_at=NOW+timedelta(minutes=1)
        state.unknown_status_since=NOW-timedelta(seconds=70)
        self.assertFalse(self.m.recover_stalled_subscriptions(now=NOW+timedelta(minutes=1)))
        self.assertEqual(self.conn.refresh_subscriptions.call_count,1)
    def test_closed_market_does_not_start_recovery_loop(self):
        self.m.handle_price_update("gold",quote(NOW,"CLOSED"),received_at=NOW)
        self.assertFalse(self.m.recover_stalled_subscriptions(now=NOW))
        self.conn.refresh_subscriptions.assert_not_called()
    def test_normal_first_candle_warmup_does_not_resubscribe(self):
        self.m._connected_at=NOW-timedelta(minutes=2)
        self.m.handle_price_update("gold",quote(NOW),received_at=NOW)
        self.assertFalse(self.m.recover_stalled_subscriptions(now=NOW))
    def test_live_prices_with_stalled_candles_resubscribe(self):
        self.m.handle_price_update("gold",quote(NOW),received_at=NOW)
        self.m._health["XAU/USD"].last_completed_m5_at=NOW-timedelta(minutes=30)
        self.assertTrue(self.m.recover_stalled_subscriptions(now=NOW))
    def test_disconnected_old_prices_do_not_cause_false_recovery(self):
        self.m.handle_price_update("gold",quote(NOW-timedelta(minutes=3),None),received_at=NOW-timedelta(minutes=3))
        self.assertFalse(self.m.recover_stalled_subscriptions(now=NOW))
    def test_recovery_discards_partial_tick_window(self):
        self.m.handle_price_update("gold",quote(NOW-timedelta(seconds=70),None),received_at=NOW-timedelta(seconds=70))
        self.assertIsNotNone(self.m.builder.open_candle("XAU/USD"))
        self.m.handle_price_update("gold",quote(NOW,None),received_at=NOW)
        self.m.recover_stalled_subscriptions(now=NOW)
        self.assertIsNone(self.m.builder.open_candle("XAU/USD"))
        self.assertEqual(self.store.count(),0)

class RestRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        with patch.dict(os.environ,{"IG_API_KEY":"offline","IG_IDENTIFIER":"offline","IG_PASSWORD":"offline"}):
            self.p=IGMarketDataProvider(cache_path=Path(self.tmp.name)/"ig.db",transport=Mock())
        self.p.candle_store=CommodityCandleStore(database_url="",sqlite_path=Path(self.tmp.name)/"candles.db")
        self.market=IGMarket("XAU/USD","Gold","EPIC.GOLD","XAUUSD")
        self.p.discover_market=Mock(return_value=self.market)
        self.p.cached_candles=Mock(return_value=None)
        self.p._historical_network_permitted=Mock(return_value=True)
        self.p._bootstrap_network_permitted=Mock(return_value=True)
    def test_empty_v2_uses_one_v3_utc_read_and_keeps_forming_bar_out(self):
        self.p._request=Mock(side_effect=[dict(prices=[]),dict(prices=[
            row(NOW-timedelta(minutes=10)),row(NOW-timedelta(minutes=5)),row(NOW)])])
        with patch("market_analyst.ig_provider.datetime",Mock(wraps=datetime,now=Mock(return_value=NOW))):
            got=self.p.get_completed_candles("XAU/USD",Timeframe.M5,2)
        self.assertEqual(len(got),2)
        self.assertEqual(got[-1].timestamp,NOW-timedelta(minutes=5))
        self.assertEqual(self.p._request.call_count,2)
        self.assertEqual(self.p._request.call_args.kwargs["version"],"3")
        self.assertIn("resolution=MINUTE_5",self.p._request.call_args.args[1])
        self.assertIn("max=6",self.p._request.call_args.args[1])
    def test_both_endpoints_empty_never_fabricate_a_candle(self):
        self.p._request=Mock(return_value=dict(prices=[]))
        with self.assertRaises(IGUnavailable):
            self.p.get_completed_candles("XAU/USD",Timeframe.M5,2)
        self.assertEqual(self.p._request.call_count,2)
        self.assertEqual(self.p.candle_store.count(),0)
    def test_local_only_timestamp_is_not_accepted_by_utc_recovery(self):
        price=row(NOW-timedelta(minutes=5));price["snapshotTime"]=price.pop("snapshotTimeUTC")
        self.p._request=Mock(return_value=dict(prices=[price]))
        got=self.p._recover_empty_intraday(self.market,Timeframe.M5,300,2,dict(prices=[]))
        self.assertEqual(got,())
    def test_recovery_refuses_fresh_request_when_allowance_circuit_is_open(self):
        self.p._historical_network_permitted=Mock(return_value=False)
        self.p._request=Mock()
        got=self.p._recover_empty_intraday(self.market,Timeframe.M5,300,2,dict(prices=[]))
        self.assertEqual(got,());self.p._request.assert_not_called()
    def test_v3_allowance_failure_opens_existing_circuit(self):
        error=IGUnavailable("limited",error_code="error.public-api.exceeded-account-historical-data-allowance")
        self.p._request=Mock(side_effect=error);self.p._open_historical_circuit=Mock()
        got=self.p._recover_empty_intraday(self.market,Timeframe.M5,300,2,dict(prices=[]))
        self.assertEqual(got,());self.p._open_historical_circuit.assert_called_once()
    def test_gap_repair_requests_whole_bounded_gap_instead_of_two_points(self):
        history=tuple(Candle(NOW-timedelta(minutes=45+5*i),100,104,99,102) for i in reversed(range(32)))
        self.p.candle_store.upsert("XAU/USD",Timeframe.M5,history,source="IG_REST")
        self.p.stream.dealing_status=Mock(return_value=dict(price_connected=True,market_active=True))
        self.p._request=Mock(return_value=dict(prices=[row(NOW-timedelta(minutes=5))]))
        with patch("market_analyst.ig_provider.datetime",Mock(wraps=datetime,now=Mock(return_value=NOW))):
            self.p.get_completed_candles("XAU/USD",Timeframe.M5,32)
        path=self.p._request.call_args.args[1]
        self.assertGreater(int(path.rsplit("/",1)[-1]),2)
        self.assertLessEqual(int(path.rsplit("/",1)[-1]),60)

class SDKRecovery(unittest.TestCase):
    def test_subscription_refresh_reuses_client_and_credentials_without_reconnect(self):
        from types import ModuleType
        package=ModuleType("lightstreamer");module=ModuleType("lightstreamer.client")
        client=Mock()
        module.LightstreamerClient=Mock(return_value=client)
        made=[]
        def make(*args):
            sub=Mock();made.append(sub);return sub
        module.Subscription=Mock(side_effect=make)
        specs=(StreamSubscription("PRICE",("PRICE:a:gold",),PRICE_FIELDS,"Pricing"),
               StreamSubscription("CHART",("CHART:gold:5MINUTE",),CHART_FIELDS,"DEFAULT"))
        with patch.dict(sys.modules,{"lightstreamer":package,"lightstreamer.client":module}):
            connection=LightstreamerSDKConnection("url","account","not-logged",specs,Mock(),Mock())
            connection.start()
            connection.refresh_subscriptions()
        self.assertEqual(len(made),4)
        self.assertEqual(client.unsubscribe.call_count,2)
        client.connect.assert_called_once()
        client.connectionDetails.setPassword.assert_called_once()
        module.LightstreamerClient.assert_called_once()
    def test_sdk_wait_calls_recovery_maintenance(self):
        import threading
        stop=threading.Event()
        connection=LightstreamerSDKConnection("url","account","not-logged",(),Mock(),Mock())
        connection._disconnected=NS(wait=lambda seconds:False)
        callback=Mock(side_effect=stop.set)
        connection.maintenance_callback=callback
        connection.wait(stop)
        callback.assert_called_once()

class RoutedGapRecovery(unittest.TestCase):
    setUp=RestRecovery.setUp
    def test_explicit_gap_window_is_utc_bounded_and_deduplicated(self):
        self.p._request=Mock(return_value=dict(prices=[row(NOW-timedelta(minutes=5)),row(NOW)]))
        with patch("market_analyst.ig_provider.datetime",Mock(wraps=datetime,now=Mock(return_value=NOW))):
            first=self.p.repair_intraday_gap("XAU/USD",32)
            second=self.p.repair_intraday_gap("XAU/USD",32)
        self.assertEqual(first,second)
        self.assertEqual(first[-1].timestamp,NOW-timedelta(minutes=5))
        self.assertEqual(self.p._request.call_count,1)
        self.assertIn("from=",self.p._request.call_args.args[1])
        self.assertIn("to=",self.p._request.call_args.args[1])
        self.assertEqual(self.p._request.call_args.kwargs["version"],"3")
    def test_empty_gap_read_preserves_unknown_instead_of_relabeling_old_data(self):
        self.p._request=Mock(return_value=dict(prices=[]))
        with patch("market_analyst.ig_provider.datetime",Mock(wraps=datetime,now=Mock(return_value=NOW))):
            got=self.p.repair_intraday_gap("XAU/USD",32)
        self.assertEqual(got,())
    def test_router_calls_utc_repair_before_yahoo_when_persistent_tail_is_stale(self):
        from market_analyst.provider_router import HybridMarketDataProvider
        history=tuple(Candle(NOW-timedelta(minutes=5*i),100,104,99,102) for i in reversed(range(10,42)))
        self.p.candle_store.upsert("XAU/USD",Timeframe.M5,history,source="IG_REST")
        self.p._request=Mock(return_value=dict(prices=[row(NOW-timedelta(minutes=5*i)) for i in reversed(range(1,11))]))
        yahoo=NS(get_completed_candles=Mock(side_effect=AssertionError("fresh broker data must precede Yahoo")))
        router=HybridMarketDataProvider(twelve_data=NS(),yfinance=yahoo,ig=self.p)
        router.commodity_twelvedata_enabled=False
        clock=Mock(wraps=datetime,now=Mock(return_value=NOW))
        with patch("market_analyst.ig_provider.datetime",clock),patch("market_analyst.market_data.datetime",clock):
            got=router.get_completed_candles("XAU/USD",Timeframe.M5,32)
        self.assertEqual(got[-1].timestamp,NOW-timedelta(minutes=5))
        self.assertEqual(len(got),32)
        yahoo.get_completed_candles.assert_not_called()
    def test_router_keeps_zero_http_when_persistent_history_is_fresh(self):
        from market_analyst.provider_router import HybridMarketDataProvider
        history=tuple(Candle(NOW-timedelta(minutes=5*i),100,104,99,102) for i in reversed(range(1,33)))
        self.p.candle_store.upsert("XAU/USD",Timeframe.M5,history,source="IG_REST")
        self.p._request=Mock(side_effect=AssertionError("must not poll when current"))
        router=HybridMarketDataProvider(twelve_data=NS(),yfinance=NS(),ig=self.p)
        router.commodity_twelvedata_enabled=False
        clock=Mock(wraps=datetime,now=Mock(return_value=NOW))
        with patch("market_analyst.ig_provider.datetime",clock),patch("market_analyst.market_data.datetime",clock):
            got=router.get_completed_candles("XAU/USD",Timeframe.M5,32)
        self.assertEqual(len(got),32);self.p._request.assert_not_called()

if __name__=="__main__":unittest.main()


