from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from market_analyst.agents.core import Candidate
from market_analyst.agents.runtime import CalendarBatch, PaperJournal, calendar_clearance, load_sizing, relevant_calendar_events
from tools.export_mt5_demo_risk import build_snapshot
from market_analyst.agents.shadow import observe_analysis
from market_analyst.models import Decision, MarketRegime, TradeIdea
from market_analyst.agents.supervisor import review_candidate
from market_analyst.models import Candle
from market_analyst.news_macro import FinancialModelingPrepCalendarSource


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 16, 12, tzinfo=UTC)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.journal = PaperJournal(Path(self.temp.name)/'paper.db')
        self.c = Candidate('TEST', 'BUY', 100, 99, 103, 99.99, 100,
                           regime='strong_trend', trend='bullish', atr=1,
                           news_status='verified_clear', equity=1000,
                           contract_value_per_price_unit=1, quantity_step=.01,
                           minimum_quantity=.01, maximum_quantity=10)

    def batch(self, **kwargs):
        values = dict(verified=True, start=self.now-timedelta(hours=1),
                      end=self.now+timedelta(days=1), fetched_at=self.now)
        values.update(kwargs)
        return CalendarBatch((), **values)

    def bar(self, index, low=100, high=101, opened=100):
        return Candle(self.now+timedelta(minutes=5*index), opened, high, low, opened)

    def open(self, candidate=None):
        candidate = candidate or self.c
        return self.journal.open(candidate, review_candidate(candidate), self.now)

    def test_empty_verified_calendar_can_clear(self):
        self.assertEqual(calendar_clearance(self.batch(), (), self.now), ('verified_clear', False))

    def test_failed_calendar_never_clears(self):
        for batch in ((), self.batch(verified=False), self.batch(fetched_at=self.now-timedelta(hours=1)),
                      self.batch(end=self.now), self.batch(fetched_at=self.now+timedelta(seconds=1))):
            self.assertEqual(calendar_clearance(batch, (), self.now)[0], 'unknown')

    def test_high_impact_window_blocks(self):
        event = SimpleNamespace(scheduled_at=self.now+timedelta(minutes=20), impact='high')
        self.assertEqual(calendar_clearance(self.batch(), (event,), self.now), ('blocked', True))

    def test_unknown_event_impact_does_not_clear(self):
        event = SimpleNamespace(scheduled_at=self.now, impact='unknown')
        self.assertEqual(calendar_clearance(self.batch(), (event,), self.now)[0], 'unknown')

    def risk_file(self, **instrument_overrides):
        instrument = dict(verified=True, source='broker export', observed_at=self.now.isoformat(),
                          value_currency='USD', value_per_price_unit=1, quantity_step=.1,
                          minimum_quantity=.1, maximum_quantity=10, quantity_unit='IG_CONTRACT',
                          estimated_slippage=.01, extra_cost_price_units=.01, costs_verified=True)
        instrument.update(instrument_overrides)
        payload = dict(verified=True, source='broker account export', observed_at=self.now.isoformat(),
                       equity=1000, account_currency='USD', instruments={'TEST': instrument})
        path = Path(self.temp.name)/'sizing.json'
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def test_broker_export_validation_and_rounding(self):
        with patch.dict(os.environ, {'V3_RISK_SNAPSHOT_PATH': str(self.risk_file())}):
            sizing, status = load_sizing('TEST', self.now)
        c = replace(self.c, **sizing)
        result = review_candidate(c)
        risk = next(f for f in result['findings'] if f['agent']=='risk_manager')
        self.assertEqual(status, 'VERIFIED_BROKER_EXPORT')
        self.assertLessEqual(risk['metrics']['rounded_risk'], 5)
        self.assertEqual(risk['metrics']['quantity_unit'], 'IG_CONTRACT')

    def test_stale_currency_unknown_symbol_and_costs_reject(self):
        for overrides in ({'value_currency':'EUR'}, {'observed_at':(self.now-timedelta(hours=1)).isoformat()},
                          {'value_per_price_unit':float('nan')}, {'costs_verified':False}, {'verified':False}):
            with patch.dict(os.environ, {'V3_RISK_SNAPSHOT_PATH': str(self.risk_file(**overrides))}):
                self.assertEqual(load_sizing('TEST', self.now)[0], {})
        with patch.dict(os.environ, {'V3_RISK_SNAPSHOT_PATH': str(self.risk_file())}):
            self.assertEqual(load_sizing('OTHER', self.now)[0], {})

    def test_minimum_size_cannot_exceed_budget(self):
        c = replace(self.c, minimum_quantity=6, maximum_quantity=10, quantity_step=1)
        self.assertIn('MINIMUM_QUANTITY_EXCEEDS_RISK_BUDGET', review_candidate(c)['blockers'])

    def test_wait_never_opens_paper(self):
        self.assertFalse(self.open(replace(self.c, news_status='unknown')))
        self.assertEqual(self.journal.metrics()['open'], 0)

    def test_unique_open_and_restart_persistence(self):
        self.assertTrue(self.open())
        self.assertFalse(self.open())
        self.assertEqual(PaperJournal(self.journal.path).metrics()['open'], 1)

    def test_buy_tp_and_idempotency(self):
        self.open()
        bar = self.bar(1, high=103.1)
        self.journal.observe('TEST', (bar,), self.now+timedelta(minutes=10))
        self.journal.observe('TEST', (bar,), self.now+timedelta(minutes=10))
        m = self.journal.metrics()
        self.assertEqual((m['sample'], m['win_rate'], m['total_r']), (1, 1, 3))

    def test_sell_stop_gap_is_conservative(self):
        c = replace(self.c, side='SELL', trend='bearish', stop=101, target=97, bid=100, ask=100.01)
        self.assertTrue(self.open(c))
        self.journal.observe('TEST', (self.bar(1, low=101, high=102.5, opened=102),), self.now+timedelta(minutes=10))
        self.assertEqual(self.journal.metrics()['total_r'], -2)

    def test_same_bar_tp_sl_is_ambiguous_not_win(self):
        self.open()
        self.journal.observe('TEST', (self.bar(1, low=98, high=104),), self.now+timedelta(minutes=10))
        self.assertEqual(self.journal.metrics()['ambiguous'], 1)
        self.assertEqual(self.journal.metrics()['sample'], 0)

    def test_partial_then_break_even_stop(self):
        self.open(replace(self.c, target2=105))
        self.journal.observe('TEST', (self.bar(1, low=100.5, high=103.1, opened=101),), self.now+timedelta(minutes=10))
        self.journal.observe('TEST', (self.bar(2, low=99.5, high=102, opened=101),), self.now+timedelta(minutes=15))
        self.assertEqual(self.journal.metrics()['total_r'], 1.5)

    def test_costs_reduce_simulated_return(self):
        self.open(replace(self.c, estimated_slippage=.05, extra_cost_price_units=.05, costs_verified=True))
        self.journal.observe('TEST', (self.bar(1, high=103.1),), self.now+timedelta(minutes=10))
        self.assertAlmostEqual(self.journal.metrics()['total_r'], 2.9/1.1)
        self.assertTrue(self.journal.metrics()['costs_included'])

    def test_no_lookahead_or_preentry_bars(self):
        self.open()
        self.journal.observe('TEST', (self.bar(-1, high=104), self.bar(1, high=104)), self.now+timedelta(minutes=6))
        self.assertEqual(self.journal.metrics()['open'], 1)

    def test_tracking_does_not_expire_or_invent_a_result(self):
        self.open()
        self.journal.observe('TEST', (), self.now+timedelta(hours=5))
        self.assertEqual(self.journal.metrics()['expired'], 0)
        self.assertEqual(self.journal.metrics()['open'], 1)
        self.assertEqual(self.journal.metrics()['sample'], 0)

    def test_fmp_success_and_failure_are_distinguished(self):
        source = FinancialModelingPrepCalendarSource(api_key='fake')
        with patch('market_analyst.news_macro.urlopen', side_effect=OSError('offline')):
            self.assertEqual(source.fetch(self.now, self.now), ())
        self.assertFalse(source.last_fetch_verified)
        with patch('market_analyst.news_macro.urlopen') as request:
            request.return_value.__enter__.return_value.read.return_value = b'[]'
            source.fetch(self.now, self.now)
        self.assertTrue(source.last_fetch_verified)

    def test_performance_is_never_proof_of_live_profitability(self):
        self.assertFalse(self.journal.metrics()['profitability_verified'])
        self.assertIsNone(self.journal.metrics()['mean_r'])

    def test_index_receives_usd_calendar_risk(self):
        event = SimpleNamespace(scheduled_at=self.now, impact='high', affected_assets=('USD',))
        selected = relevant_calendar_events('NAS100', (event,))
        self.assertEqual(calendar_clearance(self.batch(), selected, self.now), ('blocked', True))
        self.assertEqual(relevant_calendar_events('EUR/GBP', (event,)), ())

    def test_risk_file_nonobject_and_boolean_are_rejected(self):
        for text in ('[]', 'null', 'true'):
            path = Path(self.temp.name)/'bad.json'
            path.write_text(text)
            with patch.dict(os.environ, {'V3_RISK_SNAPSHOT_PATH':str(path)}):
                self.assertEqual(load_sizing('TEST', self.now)[0], {})
        with patch.dict(os.environ, {'V3_RISK_SNAPSHOT_PATH':str(self.risk_file(quantity_step=True))}):
            self.assertEqual(load_sizing('TEST', self.now)[0], {})

    def test_portfolio_limit_is_enforced_by_storage(self):
        for i in range(5):
            self.assertTrue(self.open(replace(self.c, symbol=f'TEST{i}')))
        self.assertFalse(self.open(replace(self.c, symbol='SIXTH')))

    def demo_api(self, mode=0):
        return SimpleNamespace(ACCOUNT_TRADE_MODE_DEMO=0, ORDER_TYPE_BUY=0, ORDER_TYPE_SELL=1,
            account_info=lambda:SimpleNamespace(trade_mode=mode, equity=1000, currency='USD'),
            symbol_info=lambda name:SimpleNamespace(volume_min=.1, volume_max=10, volume_step=.1, trade_tick_size=.01),
            symbol_info_tick=lambda name:SimpleNamespace(time=self.now.timestamp(), bid=100, ask=100.02),
            order_calc_profit=lambda *args:-.1)

    def test_read_only_demo_export_round_trip_and_scale_check(self):
        config = {'symbols':{'TEST':dict(broker_symbol='TEST', costs_verified=True,
            price_family_verified=True, estimated_slippage=.01, extra_cost_price_units=.01)}}
        snapshot = build_snapshot(self.demo_api(), config, self.now)
        path = Path(self.temp.name)/'export.json'
        path.write_text(json.dumps(snapshot))
        with patch.dict(os.environ, {'V3_RISK_SNAPSHOT_PATH':str(path)}):
            sizing, status = load_sizing('TEST', self.now, current_reference=100.01)
            self.assertEqual(status, 'VERIFIED_BROKER_EXPORT')
            self.assertEqual(sizing['quantity_unit'], 'MT5_LOT')
            self.assertAlmostEqual(sizing['contract_value_per_price_unit'], 100)
            self.assertEqual(load_sizing('TEST', self.now, current_reference=10000)[0], {})

    def test_exporter_refuses_real_account(self):
        with self.assertRaises(ValueError):
            build_snapshot(self.demo_api(mode=2), {'symbols':{}}, self.now)

    def test_real_bridge_to_journal_with_verified_fixtures(self):
        analysis = SimpleNamespace(asset='TEST', decision=Decision.BUY,
            regime=MarketRegime.STRONG_TREND,
            trade_idea=TradeIdea(100,100.02,99,(103,105),'demo', reference_price=100,setup_atr=1),
            review_context={'timeframe_trends':{'1h':{'direction':'bullish'}}})
        quote = SimpleNamespace(bid=99.99, ask=100, quote_timestamp=self.now)
        with patch.dict(os.environ, {'V3_RISK_SNAPSHOT_PATH':str(self.risk_file())}):
            result = observe_analysis(analysis, quote, now=self.now, calendar_batch=self.batch(),
                news_sources_verified=True, journal=self.journal)
        self.assertEqual(result['decision'], 'PAPER_CANDIDATE')
        self.assertFalse(result['live_trading_allowed'])
        self.assertFalse(result['telegram_live_signal_allowed'])
        self.assertEqual(self.journal.metrics()['open'], 1)

    def test_notebook_lists_positions_and_rejected_candidates(self):
        self.open()
        review = review_candidate(replace(self.c, news_status='unknown'))
        self.journal.record_review(review, self.now)
        path = self.journal.export_notebook(now=self.now)
        text = path.read_text(encoding='utf-8-sig')
        self.assertIn('TEST BUY | PAPER | OPEN', text)
        self.assertIn('Giris: 100.0', text)
        self.assertIn('NEWS_STATUS_UNVERIFIED', text)
        self.assertIn('Gercek broker pozisyonu veya emir kaydi degildir', text)

    def test_notebook_tracks_partial_then_close_and_survives_restart(self):
        self.open(replace(self.c, target2=105))
        bars = (self.bar(1, low=100.5, high=103.1, opened=101),
                self.bar(2, low=99.5, high=102, opened=101))
        self.journal.observe('TEST', bars, self.now+timedelta(minutes=15))
        again = PaperJournal(self.journal.path)
        again.observe('TEST', bars, self.now+timedelta(minutes=15))
        text = again.export_notebook().read_text(encoding='utf-8-sig')
        self.assertIn('TP1_YARIM_KAPANIS_STOP_GIRISE', text)
        self.assertEqual(text.count('| CLOSED |'), 1)
        self.assertIn('Tahmini sonuc R: 1.5', text)
        self.assertIn('Acik paper pozisyon yok', text)

    def test_empty_notebook_does_not_invent_trades(self):
        path = self.journal.export_notebook()
        self.assertIn('Acik paper pozisyon yok', path.read_text(encoding='utf-8-sig'))
        self.assertEqual(self.journal.metrics()['sample'], 0)

    def test_notebook_write_failure_preserves_position(self):
        self.open()
        with patch('market_analyst.agents.runtime.os.replace', side_effect=OSError('disk')):
            with self.assertRaises(OSError):
                self.journal.export_notebook()
        self.assertEqual(self.journal.metrics()['open'], 1)
        self.assertEqual(list(Path(self.temp.name).glob('*.tmp')), [])

    def test_notebook_cannot_overwrite_database(self):
        with patch.dict(os.environ, {'V3_POSITION_NOTEBOOK_PATH':self.journal.path}):
            with self.assertRaises(ValueError):
                self.journal.export_notebook()


