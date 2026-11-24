"""A stale EPIC may change only after coherent, current broker UTC evidence."""
from datetime import UTC,datetime,timedelta
from types import SimpleNamespace as NS
from unittest.mock import Mock
import unittest
from market_analyst.market_recovery import recover_cached_market
from market_analyst.ig_provider import IGMarket
NOW=datetime(2026,11,24,19,30,tzinfo=UTC)
def candidate(**kwargs):
    return dict(dict(epic="GOLD.NEW",instrumentName="Spot Gold ($100)",
        marketStatus="TRADEABLE",instrumentType="COMMODITIES",expiry="DFB",
        streamingPricesAvailable=True,bid=100,offer=102),**kwargs)
def prices(at):
    return dict(prices=[dict(snapshotTimeUTC=at.isoformat(),
        openPrice=dict(bid=100,ask=102),highPrice=dict(bid=102,ask=104),
        lowPrice=dict(bid=99,ask=101),closePrice=dict(bid=101,ask=103))])
class MarketRecovery(unittest.TestCase):
    def provider(self,responses):
        return NS(_request=Mock(side_effect=responses),_write_discovery=Mock(),_markets={},
            _paper_quote_cache=NS(quotes={"XAU/USD":"old"},next_refresh=999),
            stream=NS(_thread=None,stop=Mock(),start=Mock()),
            _history_offset_minutes=480,_metrics=dict(historical_requests=0,historical_points_requested=0),
            _historical_network_permitted=Mock(return_value=True),
            _bootstrap_network_permitted=Mock(return_value=True),_open_historical_circuit=Mock())
    def recover(self,p):
        return recover_cached_market(p,"XAU/USD",IGMarket("XAU/USD","Old Gold","GOLD.OLD","XAUUSD"),
            now=NOW,boundary=NOW-timedelta(minutes=5),start=NOW-timedelta(hours=2),points=24,reference=101)
    def test_active_cash_replacement_requires_real_fresh_utc_closes(self):
        p=self.provider([dict(snapshot=dict(marketStatus="OFFLINE")),
            dict(markets=[candidate()]),prices(NOW-timedelta(minutes=5))])
        got=self.recover(p)
        self.assertEqual(got[-1].timestamp,NOW-timedelta(minutes=5))
        self.assertEqual(p._markets["XAU/USD"].ig_epic,"GOLD.NEW")
        p._write_discovery.assert_called_once()
        self.assertEqual(p._paper_quote_cache.quotes,{})
        self.assertEqual(p._paper_quote_cache.next_refresh,0)
    def test_regular_closure_keeps_original_market(self):
        p=self.provider([dict(snapshot=dict(marketStatus="CLOSED"))])
        self.assertEqual(self.recover(p),())
        self.assertEqual(p._request.call_count,1)
        p._write_discovery.assert_not_called()
    def test_dated_contracts_and_wrong_price_family_are_not_candidates(self):
        p=self.provider([dict(snapshot=dict(marketStatus="OFFLINE")),
            dict(markets=[candidate(expiry="DEC-26"),candidate(bid=200,offer=202)])])
        self.assertEqual(self.recover(p),())
        self.assertEqual(p._request.call_count,2)
        p._write_discovery.assert_not_called()
    def test_stale_history_does_not_change_cached_epic(self):
        p=self.provider([dict(snapshot=dict(marketStatus="OFFLINE")),
            dict(markets=[candidate()]),prices(NOW-timedelta(hours=2))])
        self.assertEqual(self.recover(p),())
        p._write_discovery.assert_not_called()
    def test_recovery_is_bounded_to_once_per_half_hour(self):
        p=self.provider([dict(snapshot=dict(marketStatus="OFFLINE")),dict(markets=[])])
        self.assertEqual(self.recover(p),())
        self.assertEqual(self.recover(p),())
        self.assertEqual(p._request.call_count,2)
    def test_offline_catalog_is_retried_after_next_five_minute_boundary(self):
        p=self.provider([dict(snapshot=dict(marketStatus="OFFLINE")),dict(markets=[]),
            dict(snapshot=dict(marketStatus="OFFLINE")),dict(markets=[])])
        self.recover(p)
        recover_cached_market(p,"XAU/USD",IGMarket("XAU/USD","Old Gold","GOLD.OLD","XAUUSD"),
            now=NOW+timedelta(minutes=5),boundary=NOW,start=NOW-timedelta(hours=2),points=24,reference=101)
        self.assertEqual(p._request.call_count,4)
    def test_regular_closure_still_avoids_five_minute_catalog_polling(self):
        p=self.provider([dict(snapshot=dict(marketStatus="EDITS_ONLY"))])
        self.recover(p)
        recover_cached_market(p,"XAU/USD",IGMarket("XAU/USD","Old Gold","GOLD.OLD","XAUUSD"),
            now=NOW+timedelta(minutes=5),boundary=NOW,start=NOW-timedelta(hours=2),points=24,reference=101)
        self.assertEqual(p._request.call_count,1)
    def test_ig_spot_metal_currency_classification_is_validated_with_fresh_bars(self):
        for symbol,name in (("XAU/USD","Spot Gold ($1)"),("XAG/USD","Spot Silver ($1)")):
            with self.subTest(symbol=symbol):
                p=self.provider([dict(snapshot=dict(marketStatus="OFFLINE")),
                    dict(markets=[candidate(epic="CS.D.SPOT.BMU.IP",instrumentName=name,
                        instrumentType="CURRENCIES",expiry="-")]),prices(NOW-timedelta(minutes=5))])
                got=recover_cached_market(p,symbol,IGMarket(symbol,"Old","OLD","MT5"),
                    now=NOW,boundary=NOW-timedelta(minutes=5),start=NOW-timedelta(hours=2),points=24,reference=101)
                self.assertTrue(got)
                self.assertEqual(p._markets[symbol].ig_epic,"CS.D.SPOT.BMU.IP")
    def test_currency_type_is_not_a_generic_commodity_bypass(self):
        bad=[candidate(epic="CS.D.GOLD.IP",instrumentType="CURRENCIES",instrumentName=n,expiry="-")
             for n in ("Weekend Spot Gold","Gold EUR","Gold Silver Ratio","Gold option","Gold")]
        p=self.provider([dict(snapshot=dict(marketStatus="OFFLINE")),dict(markets=bad)])
        self.assertEqual(self.recover(p),())
        p._write_discovery.assert_not_called()
    def test_currency_spot_with_stale_history_cannot_replace_cached_market(self):
        p=self.provider([dict(snapshot=dict(marketStatus="OFFLINE")),
            dict(markets=[candidate(epic="CS.D.GOLD.IP",instrumentType="CURRENCIES",expiry="-")]),
            prices(NOW-timedelta(hours=2))])
        self.assertEqual(self.recover(p),())
        p._write_discovery.assert_not_called()
    def test_alternate_cfd_must_not_be_option_ratio_or_other_currency(self):
        items=[candidate(instrumentType="OPT_COMMODITIES"),candidate(instrumentName="Gold Silver Ratio"),
               candidate(instrumentName="Gold EUR"),candidate(marketStatus="CLOSED")]
        p=self.provider([dict(snapshot=dict(marketStatus="OFFLINE")),dict(markets=items)])
        self.assertEqual(self.recover(p),())
        p._write_discovery.assert_not_called()

if __name__=="__main__":unittest.main()
