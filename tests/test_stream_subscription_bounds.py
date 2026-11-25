"""One connection, bounded item lists, no reauthentication storm on rejection."""
import threading,unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch
import sys
from types import ModuleType
from market_analyst.ig_streaming import (IGStreamingManager,IG_STREAM_SYMBOLS,
    IGSubscriptionRejected,LightstreamerSDKConnection,StreamSubscription,IG_CORE_STREAM_SYMBOLS)

class SubscriptionBounds(unittest.TestCase):
    def provider(self):
        return NS(authenticate=Mock(return_value=True),lightstreamer_endpoint='https://public.test',
                  account_id='not-a-secret-test-id',streaming_password='test-only',
                  discover_market=lambda s:NS(ig_epic='EPIC.'+s.replace('/',''),canonical_symbol=s))
    def test_full_scan_universe_uses_at_most_40_channels_on_one_connection(self):
        calls=[];provider=self.provider();manager=None
        def factory(*args):
            calls.append(args[3])
            return NS(start=lambda:None,close=Mock(),wait=lambda stop:stop.set())
        manager=IGStreamingManager(provider,Mock(),transport_factory=factory)
        manager._run()
        self.assertEqual(len(calls),1)
        self.assertEqual(len(calls[0]),2)
        self.assertEqual(sum(len(s.items) for s in calls[0] if s.name=='PRICE'),len(IG_STREAM_SYMBOLS))
        self.assertEqual(sum(len(s.items) for s in calls[0] if s.name=='CHART'),len(IG_CORE_STREAM_SYMBOLS))
        self.assertLessEqual(sum(len(s.items) for s in calls[0]),40)
    def test_sdk_splits_item_lists_without_opening_another_client(self):
        client=Mock();created=[]
        class Subscription:
            def __init__(self,mode,items,fields):
                self.items=items;created.append(self)
            def setDataAdapter(self,value):pass
            def addListener(self,value):pass
        parent=ModuleType('lightstreamer');parent.__path__=[]
        child=ModuleType('lightstreamer.client')
        child.LightstreamerClient=Mock(return_value=client);child.Subscription=Subscription
        parent.client=child
        specs=[StreamSubscription(name,tuple(name+str(i) for i in range(25 if name=='PRICE' else 15)),('field',),'adapter')
               for name in ('PRICE','CHART')]
        c=LightstreamerSDKConnection('public','public','test',specs,lambda *a:None,lambda *a:None)
        with patch.dict(sys.modules,{'lightstreamer':parent,'lightstreamer.client':child}):c.start()
        self.assertEqual(len(created),3)
        self.assertTrue(all(len(s.items)<=20 for s in created))
        self.assertEqual(sum(len(s.items) for s in created),40)
        client.connect.assert_called_once()
        c.close();client.disconnect.assert_called_once()
    def test_sdk_refuses_channel_budget_excess_before_connecting(self):
        spec=StreamSubscription('PRICE',tuple(str(i) for i in range(41)),('field',),'adapter')
        with self.assertRaises(IGSubscriptionRejected):
            LightstreamerSDKConnection('public','public','test',(spec,),lambda *a:None,lambda *a:None)
    def test_subscription_rejection_falls_back_without_forced_authentication(self):
        provider=self.provider();calls=[];waits=[]
        def factory(*args):
            calls.append(args[3])
            def wait(stop):
                if len(calls)==1:raise IGSubscriptionRejected('public rejection')
                stop.set()
            return NS(start=lambda:None,close=Mock(),wait=wait)
        manager=IGStreamingManager(provider,Mock(),transport_factory=factory)
        manager._sleep_interruptibly=lambda seconds:waits.append(seconds)
        manager._run()
        self.assertTrue(manager._forex_stream_disabled)
        self.assertEqual(len(calls),2)
        self.assertTrue(all(not c.kwargs.get('force') for c in provider.authenticate.call_args_list))
        self.assertEqual(waits,[60])
        self.assertEqual(sum(len(s.items) for s in calls[1] if s.name=='PRICE'),15)
    def test_zero_subscription_error_code_is_still_an_explicit_rejection(self):
        client=LightstreamerSDKConnection('public','public','test',(),lambda *a:None,lambda *a:None)
        client._subscription_error=0;client._disconnected.set()
        with self.assertRaises(IGSubscriptionRejected):client.wait(threading.Event())
    def test_unsubscribed_forex_is_not_marked_connected_in_fallback(self):
        manager=IGStreamingManager(self.provider(),Mock())
        manager._epic_to_symbol={'PUBLIC.GOLD':'XAU/USD'}
        manager._connection_status(True,'CONNECTED:WS-STREAMING')
        self.assertFalse(manager.dealing_status('EUR/USD')['price_connected'])
        self.assertTrue(manager.dealing_status('XAU/USD')['price_connected'])

if __name__=='__main__':unittest.main()

