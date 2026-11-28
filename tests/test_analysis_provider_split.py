"""Budgeted provider split: verified quotas, coherent candles, guards and routing."""
from contextlib import closing
from datetime import UTC,datetime,timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock,patch
import json,os,sqlite3,tempfile,unittest
from market_analyst.analysis_split import QuotaAnalysisSplit,capacity,verified_plan,PRIMARY,HISTORY,report_lines
from market_analyst.request_budget import RequestBudget,RequestBudgetExhausted
from market_analyst.models import Candle,Timeframe
from market_analyst.market_data import MarketDataUnavailable,TwelveDataV2Provider
from market_analyst.assets import PROFILES
NOW=datetime(2026,11,27,0,30,tzinfo=UTC)

def bars(now=NOW):
    end=datetime.fromtimestamp(int(now.timestamp())//300*300,tz=UTC)
    return tuple(Candle(end-timedelta(minutes=5*(HISTORY-i)),1.1,1.1002,1.0998,1.10001) for i in range(HISTORY))

class FakeTD:
    def __init__(self,path,*,key="test-private-key",paid=False):
        self.cache_path=path;self.api_key=key;self.request_delay=0
        self.budget=RequestBudget(path);self.data=bars()
        self._get=Mock(side_effect=self.usage)
        self.get_completed_candles=Mock(side_effect=self.fetch)
        self.cached_candles=Mock(side_effect=lambda *args,**kwargs:self.data)
        self.paid=paid
    def usage(self,*args,**kwargs):
        self.budget.consume(now=NOW)
        result=dict(plan_limit=55 if self.paid else 8,current_usage=1)
        if not self.paid:result.update(plan_daily_limit=800,daily_usage=1)
        return result
    def fetch(self,*args,**kwargs):
        self.budget.consume(now=NOW)
        return self.data

def setup(tmp,**kwargs):
    td=FakeTD(Path(tmp)/"td.db",**kwargs)
    yf=NS(prepare_scan=Mock(),get_completed_candles=Mock(return_value=td.data[-260:]),
          freshness_metadata=Mock(return_value={"source":"YAHOO"}),
          prepare_m5_refresh=Mock(return_value=dict(requested=(),updated=(),failed=())))
    parent=NS(twelve_data=td,yfinance=yf,ig=NS(),_effective_sources={})
    lab=QuotaAnalysisSplit(parent,clock=lambda:NOW)
    return lab,parent

def quote(**kwargs):
    return dict(available=True,delay_status="REALTIME",new_entry_allowed=True,
                mid=1.10001,spread=.00002,quote_at=NOW.isoformat(),**kwargs)

class VerifiedAccounting(unittest.TestCase):
    def test_free_budget_cannot_allocate_24_but_allows_two(self):
        self.assertEqual(capacity(650,8),2)
        self.assertLessEqual(capacity(650,8)*288+40,650)
        self.assertEqual(capacity(300,8),0)
    def test_paid_capacity_respects_time_and_operator_caps(self):
        self.assertEqual(capacity(8500,55,request_delay=1),24)
        self.assertEqual(capacity(650,55,request_delay=1),2)
        self.assertLess(capacity(8500,55,request_delay=10),24)
    def test_invalid_quota_not_treated_as_paid_unlimited(self):
        for raw in ({},{"status":"error","plan_limit":55,"current_usage":0},
                    {"plan_limit":True,"current_usage":0},
                    {"plan_limit":8,"current_usage":0,"plan_daily_limit":800}):
            with self.assertRaises(ValueError):verified_plan(raw)
    def test_verified_minute_cap_is_atomic_and_persistent(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp)/"budget.db";b=RequestBudget(p)
            b.configure_verified_limits(800,650,8,now=NOW)
            for _ in range(8):b.consume(now=NOW)
            with self.assertRaises(RequestBudgetExhausted):b.consume(now=NOW)
            again=RequestBudget(p)
            again.configure_verified_limits(800,650,8,now=NOW)
            with self.assertRaises(RequestBudgetExhausted):again.consume(now=NOW)
            again.consume(now=NOW+timedelta(minutes=1))
            self.assertEqual(again.snapshot(now=NOW).used_today,9)
    def test_remote_account_usage_and_reserved_counts_never_rewind(self):
        with tempfile.TemporaryDirectory() as tmp:
            b=RequestBudget(Path(tmp)/"b.db")
            b.consume(now=NOW);b.consume(now=NOW,reserved=True)
            b.configure_verified_limits(800,650,8,remote_daily_used=100,now=NOW)
            s=b.snapshot(now=NOW)
            self.assertEqual(s.used_today,100)
            self.assertEqual(s.used_operational+s.used_reserved,100)
            self.assertGreaterEqual(s.used_reserved,1)
            b.configure_verified_limits(800,650,8,remote_daily_used=10,now=NOW)
            self.assertEqual(b.snapshot(now=NOW).used_today,100)
    def test_remote_daily_limit_prevents_any_extra_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            b=RequestBudget(Path(tmp)/"b.db")
            b.configure_verified_limits(800,650,8,remote_daily_used=800,now=NOW)
            with self.assertRaises(RequestBudgetExhausted):b.consume(now=NOW)
    def test_unknown_key_alias_supported_without_logging_it(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{"TWELVE_KEY":"","TWELVEDATA_API_KEY":"private-alias"}):
            td=TwelveDataV2Provider(cache_path=Path(tmp)/"cache.db")
            self.assertEqual(td.api_key,"private-alias")

class AllocationAndCoherence(unittest.TestCase):
    def test_free_plan_routes_two_to_td_and_46_to_yahoo(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            with patch("market_analyst.paper_costs.capture_quote",return_value=quote()):
                result=lab.prepare({s:{} for s in PROFILES})
            self.assertEqual(len(lab.active_td),2)
            self.assertEqual(len(result["yahoo_symbols"]),46)
            self.assertEqual(parent.twelve_data.get_completed_candles.call_count,2)
            self.assertNotIn("test-private-key",json.dumps(result))
    def test_three_primary_frames_come_from_one_m5_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            with patch("market_analyst.paper_costs.capture_quote",return_value=quote()):
                lab.prepare({"EUR/USD":{},"GBP/USD":{}})
            calls=parent.twelve_data.get_completed_candles.call_count
            for tf in PRIMARY:
                values=lab.get("EUR/USD",tf,260)
                self.assertGreaterEqual(len(values),32)
                self.assertEqual(parent._effective_sources[("EUR/USD",tf)],"twelvedata_split")
            self.assertEqual(parent.twelve_data.get_completed_candles.call_count,calls)
            self.assertEqual(parent.yfinance.get_completed_candles.call_count,0)
    def test_higher_context_remains_yahoo_without_splicing_primary_candles(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            with patch("market_analyst.paper_costs.capture_quote",return_value=quote()):
                lab.prepare({"EUR/USD":{}})
            lab.get("EUR/USD",Timeframe.DAILY,260)
            self.assertEqual(parent._effective_sources[("EUR/USD",Timeframe.DAILY)],"yfinance")
            self.assertEqual(parent._effective_sources.get(("EUR/USD",Timeframe.M5)),None)
            self.assertIn("EUR/USD",lab.active_td)
    def test_same_boundary_and_restart_cannot_spend_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            with patch("market_analyst.paper_costs.capture_quote",return_value=quote()):
                lab.prepare({"EUR/USD":{},"GBP/USD":{}})
                lab.prepare({"EUR/USD":{},"GBP/USD":{}})
                resumed=QuotaAnalysisSplit(parent,clock=lambda:NOW)
                resumed.prepare({"EUR/USD":{},"GBP/USD":{}})
            self.assertEqual(parent.twelve_data._get.call_count,1)
            self.assertEqual(parent.twelve_data.get_completed_candles.call_count,2)
    def test_no_key_yahoo_only_is_explicit_and_does_not_spend(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp,key="")
            result=lab.prepare({s:{} for s in PROFILES})
            self.assertEqual(result["quota"]["status"],"MISSING_TWELVEDATA_KEY")
            self.assertEqual(len(result["yahoo_symbols"]),48)
            parent.twelve_data._get.assert_not_called()
    def test_unverified_account_retries_are_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            parent.twelve_data._get.side_effect=RuntimeError("credential-must-not-be-logged")
            with self.assertLogs("market_analyst.analysis_split",level="WARNING") as logs:
                first=lab.prepare({"EUR/USD":{}})
            second=lab.prepare({"EUR/USD":{}})
            self.assertEqual(first["quota"]["status"],"ACCOUNT_AUDIT_FAILED")
            self.assertEqual(second["quota"]["status"],"ACCOUNT_AUDIT_BACKOFF")
            self.assertNotIn("credential-must-not-be-logged","".join(logs.output))
            parent.twelve_data._get.assert_called_once()
    def test_price_mismatch_uses_yahoo_for_all_three_primary_frames(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            bad=quote();bad["mid"]=1.2
            with patch("market_analyst.paper_costs.capture_quote",return_value=bad):
                result=lab.prepare({"EUR/USD":{}})
            self.assertFalse(lab.active_td)
            self.assertEqual(result["allocation_checks"]["EUR/USD"]["reason"],"TD_IG_PRICE_ALIGNMENT_FAILED")
            for tf in PRIMARY:lab.get("EUR/USD",tf,260)
            self.assertTrue(all(p=="yfinance" for p in parent._effective_sources.values()))
    def test_missing_ig_quote_does_not_become_a_verified_td_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            with patch("market_analyst.paper_costs.capture_quote",return_value={"available":False}):
                result=lab.prepare({"EUR/USD":{}})
            self.assertFalse(lab.active_td)
            self.assertEqual(result["allocation_checks"]["EUR/USD"]["reason"],"IG_QUOTE_UNVERIFIED")
    def test_incomplete_h1_groups_cannot_be_synthesized(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            missing=NOW.replace(minute=0)-timedelta(minutes=15)
            parent.twelve_data.data=tuple(b for b in parent.twelve_data.data if b.timestamp!=missing)
            with patch("market_analyst.paper_costs.capture_quote",return_value=quote()):
                result=lab.prepare({"EUR/USD":{}})
            self.assertFalse(lab.active_td)
            self.assertEqual(result["allocation_checks"]["EUR/USD"]["reason"],"TD_SPLIT_HISTORY_STALE_OR_GAPPED")
    def test_verified_paid_plan_can_use_larger_allocation(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{},clear=False):
            lab,parent=setup(tmp,paid=True)
            with patch("market_analyst.paper_costs.capture_quote",return_value=quote()):
                result=lab.prepare({s:{} for s in PROFILES})
            self.assertEqual(len(lab.active_td),24)
            self.assertEqual(len(result["yahoo_symbols"]),24)
    def test_freshness_uses_td_data_and_explicit_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            with patch("market_analyst.paper_costs.capture_quote",return_value=quote()):
                lab.prepare({"EUR/USD":{}})
            for tf in PRIMARY:
                result=lab.freshness("EUR/USD",tf,260)
                self.assertTrue(result["data_fresh"])
                self.assertIn("TWELVEDATA_SPLIT",result["source"])

class YahooAndReports(unittest.TestCase):
    def test_yahoo_local_budget_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp)
            lab.reserve_yahoo(96)
            with self.assertRaises(MarketDataUnavailable):lab.reserve_yahoo(1)
            resumed=QuotaAnalysisSplit(parent,clock=lambda:NOW)
            with self.assertRaises(MarketDataUnavailable):resumed.reserve_yahoo(1)
    def test_yahoo_day_cap_survives_minute_changes(self):
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{"YFINANCE_LOCAL_SYMBOLS_PER_DAY":"100"}):
            lab,parent=setup(tmp);lab.reserve_yahoo(96)
            lab.clock=lambda:NOW+timedelta(minutes=1)
            lab.reserve_yahoo(4)
            with self.assertRaises(MarketDataUnavailable):lab.reserve_yahoo(1)
    def test_report_reads_only_and_missing_report_creates_no_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/"main.db"
            self.assertIn("henuz"," ".join(report_lines(root)))
            self.assertEqual(list(Path(tmp).iterdir()),[])
            lab,parent=setup(tmp,key="");lab.prepare({s:{} for s in PROFILES})
            before={p:p.read_bytes() for p in Path(tmp).glob("*.sqlite3")}
            text="\n".join(report_lines(root))
            self.assertIn("Twelve Data: 0 | Yahoo: 48",text)
            self.assertEqual(before,{p:p.read_bytes() for p in Path(tmp).glob("*.sqlite3")})
    def test_router_opt_in_does_not_route_analysis_to_ig(self):
        from market_analyst.provider_router import HybridMarketDataProvider
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{"ANALYSIS_PROVIDER_SPLIT_ENABLED":"true","TWELVE_KEY":"","TWELVEDATA_API_KEY":""}):
            td=TwelveDataV2Provider(cache_path=Path(tmp)/"td.db")
            yf=NS(prepare_scan=Mock(),get_completed_candles=Mock(return_value=bars()[-260:]),
                  freshness_metadata=Mock(return_value={"data_fresh":True}))
            ig=Mock()
            provider=HybridMarketDataProvider(twelve_data=td,yfinance=yf,ig=ig)
            provider.prepare_scan({"XAU/USD":{},"EUR/USD":{}})
            for symbol in ("XAU/USD","EUR/USD"):
                for tf in PRIMARY:
                    provider.get_completed_candles(symbol,tf,260)
                    self.assertEqual(provider.effective_provider_name(symbol,tf),"yfinance")
            ig.get_completed_candles.assert_not_called()

class YahooBudgetPriority(unittest.TestCase):
    def test_primary_frames_get_budget_before_context_only_in_split_mode(self):
        from market_analyst.yfinance_provider import YFinanceProvider
        for guarded in (False,True):
            fake=NS(_metrics={},cached_candles=Mock(return_value=bars()[-260:]))
            if guarded:fake._split_request_guard=lambda units:None
            YFinanceProvider.prepare_scan(fake,{"EUR/JPY":{}})
            actual=[call.args[1] for call in fake.cached_candles.call_args_list]
            expected=([Timeframe.M5,Timeframe.M15,Timeframe.H1,Timeframe.DAILY,Timeframe.WEEKLY]
                      if guarded else [Timeframe.WEEKLY,Timeframe.DAILY,Timeframe.H1,Timeframe.M15,Timeframe.M5])
            self.assertEqual(actual,expected)

class IGAnalysisRouting(unittest.TestCase):
    def test_closed_market_status_is_sampled_without_an_actionable_candidate(self):
        from market_analyst.ig_provider import IGMarketDataProvider
        from market_analyst.scan_health import enrich
        class Broker(IGMarketDataProvider):
            @property
            def configured(self):return True
            def __init__(self):
                self._markets={s:NS(ig_epic=s) for s in ('EUR/USD','GBP/USD')}
                self.environment='demo'
                self._request=Mock(return_value=dict(marketDetails=[
                    dict(instrument=dict(epic=s),snapshot=dict(marketStatus='CLOSED',
                        updateTimestampUTC=int(NOW.timestamp()*1000),delayTime=0,bid=1.1,offer=1.1001))
                    for s in self._markets]))
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp);parent.ig=Broker()
            with patch('market_analyst.paper_costs.capture_quote',side_effect=AssertionError('No entry review on a closed market')):
                result=lab.prepare({'EUR/USD':{},'GBP/USD':{}})
            parent.ig._request.assert_called_once()
            parent.twelve_data.get_completed_candles.assert_not_called()
            self.assertTrue(all(c['reason']=='IG_MARKET_CLOSED' for c in result['allocation_checks'].values()))
            health=enrich(dict(assets={s:dict(health={}) for s in ('EUR/USD','GBP/USD')}),parent,datetime.now(UTC))
            self.assertEqual(health['data_coverage']['broker_closed'],2)
            self.assertEqual(health['data_coverage']['current_data'],0)
            self.assertTrue(health['data_coverage']['all_resolved'])

    def test_configured_ig_routes_all_15_non_fx_without_td_credits(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp);parent.ig.configured=True
            with patch("market_analyst.paper_costs.capture_quote",return_value=quote()):
                result=lab.prepare({s:{} for s in PROFILES})
            self.assertEqual(len(result["ig_symbols"]),15)
            self.assertEqual(len(result["yahoo_symbols"]),31)
            self.assertEqual(len(result["active_twelvedata"]),2)
            self.assertEqual(parent.twelve_data.get_completed_candles.call_count,2)
            self.assertEqual(len(parent.yfinance._split_excluded_primary),17)
            self.assertIn("BRENT",result["ig_symbols"])
            self.assertFalse(lab.uses_ig("USD/JPY"))
            text="\n".join(report_lines(Path(tmp)/"main.db"))
            self.assertIn("IG: 15",text)
            self.assertIn("guncel veri sayisi degildir",text)

    def test_ig_refresh_uses_existing_budgeted_path_without_yahoo_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            lab,parent=setup(tmp);parent.ig.configured=True
            parent._refresh_legacy_m5=Mock(return_value=dict(requested=("NAS100","XAU/USD"),updated=("NAS100",),failed=("XAU/USD",)))
            result=lab.refresh_m5(("NAS100","XAU/USD","USD/JPY"),NOW)
            parent._refresh_legacy_m5.assert_called_once_with(("NAS100","XAU/USD"),NOW,limit=260)
            parent.yfinance.prepare_m5_refresh.assert_called_once_with(["USD/JPY"],NOW,limit=260)
            self.assertEqual(result["updated"],("NAS100",))
            self.assertEqual(result["failed"],("XAU/USD",))

    def test_router_restores_commodity_route_and_protects_shared_td_budget(self):
        from market_analyst.provider_router import HybridMarketDataProvider
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{"ANALYSIS_PROVIDER_SPLIT_ENABLED":"true","COMMODITY_TWELVEDATA_ENABLED":"true"}):
            td=TwelveDataV2Provider(cache_path=Path(tmp)/"td.db")
            provider=HybridMarketDataProvider(twelve_data=td,yfinance=Mock(),ig=NS(configured=True))
            self.assertFalse(provider.commodity_twelvedata_enabled)
            provider._commodity_completed_candles=Mock(return_value=bars()[-260:])
            provider.analysis_split.get=Mock(side_effect=AssertionError("IG asset routed to Yahoo/TD"))
            for tf in PRIMARY:provider.get_completed_candles("XAU/USD",tf,260)
            self.assertEqual(provider._commodity_completed_candles.call_count,3)
            provider.analysis_split.get.assert_not_called()

    def test_router_restores_persisted_index_m5_without_rest(self):
        from market_analyst.provider_router import HybridMarketDataProvider
        with tempfile.TemporaryDirectory() as tmp,patch.dict(os.environ,{"ANALYSIS_PROVIDER_SPLIT_ENABLED":"true","IG_INDEX_INTRADAY_ENABLED":"true"}):
            td=TwelveDataV2Provider(cache_path=Path(tmp)/"td.db");ig=Mock();ig.configured=True
            provider=HybridMarketDataProvider(twelve_data=td,yfinance=Mock(),ig=ig)
            provider._persistent_ig_m5=Mock(return_value=(bars()[-260:],"OK"))
            actual=provider.get_completed_candles("NAS100",Timeframe.M5,260)
            self.assertEqual(len(actual),260)
            self.assertEqual(provider.effective_provider_name("NAS100",Timeframe.M5),"ig_persistent")
            ig.get_completed_candles.assert_not_called()

if __name__=="__main__":unittest.main()
