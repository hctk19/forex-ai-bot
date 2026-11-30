"""A MERGE state value must not turn into a new completed candle."""
import unittest
from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from pathlib import Path
from market_analyst.ig_streaming import chart_completion_event, chart_event_payload, CHART_FIELDS, IGChartM5CandleBuilder
from market_analyst.commodity_store import CommodityCandleStore
from market_analyst.models import Candle, Timeframe


class Update:
    def __init__(self, values, *, snapshot=False, changed=()):
        self.values=values; self.snapshot=snapshot; self.changed=set(changed)
    def getValue(self, field):return self.values.get(field)
    def isSnapshot(self):return self.snapshot
    def isValueChanged(self, field):return field in self.changed
    def getItemName(self):return 'CHART:TEST:5MINUTE'


class ChartCompletionEvents(unittest.TestCase):
    def test_open_stamped_chart_does_not_overwrite_previous_price_bar(self):
        start=datetime(2026,11,30,23,45,tzinfo=UTC)
        utm=str(int(start.timestamp()*1000))
        values={'UTM':utm,'CONS_END':'1'}
        for side,offset in (('BID',0),('OFR',2)):
            values.update({side+'_'+key:str(value+offset) for key,value in zip(('OPEN','HIGH','LOW','CLOSE'),(100,104,99,103))})
        forming={}
        chart_event_payload(Update(dict(values,CONS_END='0'),snapshot=True),CHART_FIELDS,forming)
        payload=chart_event_payload(Update(values,changed=('CONS_END',)),CHART_FIELDS,forming)
        with TemporaryDirectory() as tmp:
            store=CommodityCandleStore(database_url='',sqlite_path=Path(tmp)/'candles.sqlite3')
            store.upsert('NAS100',Timeframe.M5,(
                Candle(start-timedelta(minutes=5),100,103,99,102),
                Candle(start,101,105,100,104)),source='IG_STREAM')
            builder=IGChartM5CandleBuilder(store)
            builder.on_update('NAS100',payload,received_at=start+timedelta(minutes=5,seconds=1))
            rows=store.completed_candles('NAS100',Timeframe.M5,10)
            self.assertEqual([b.close for b in rows],[102,104])
            self.assertGreater(rows[-1].close-rows[-2].close,0)

    def test_real_open_stamped_m5_closes_promote_the_correct_hour(self):
        start=datetime(2026,11,30,20,tzinfo=UTC)
        forming={}
        with TemporaryDirectory() as tmp:
            store=CommodityCandleStore(database_url='',sqlite_path=Path(tmp)/'candles.sqlite3')
            builder=IGChartM5CandleBuilder(store)
            for i in range(12):
                stamp=start+timedelta(minutes=5*i)
                values={'UTM':str(int(stamp.timestamp()*1000)),'CONS_END':'0'}
                for side,offset in (('BID',0),('OFR',2)):
                    values.update({side+'_'+key:str(value+i+offset) for key,value in zip(('OPEN','HIGH','LOW','CLOSE'),(100,104,99,103))})
                chart_event_payload(Update(values),CHART_FIELDS,forming)
                payload=chart_event_payload(Update(dict(values,CONS_END='1'),changed=('CONS_END',)),CHART_FIELDS,forming)
                builder.on_update('NAS100',payload,received_at=stamp+timedelta(minutes=5,seconds=1))
            hourly=store.completed_candles('NAS100',Timeframe.H1,10)
            self.assertEqual(len(hourly),1)
            self.assertEqual(hourly[0].timestamp,start)
            self.assertEqual((hourly[0].open,hourly[0].close),(101,115))

    def test_production_open_timestamp_is_not_subtracted_again(self):
        # Observed on all 14 active products: 23:45 UTM closes at 23:50.
        start=datetime(2026,11,30,23,45,tzinfo=UTC)
        utm=str(int(start.timestamp()*1000))
        forming={}
        self.assertIsNone(chart_event_payload(Update({'UTM':utm,'CONS_END':'0'},snapshot=True),CHART_FIELDS,forming))
        values={'UTM':utm,'CONS_END':'1'}
        for side,offset in (('BID',0),('OFR',2)):
            values.update({side+'_'+key:str(value+offset) for key,value in zip(('OPEN','HIGH','LOW','CLOSE'),(100,104,99,103))})
        event=Update(values,changed=('CONS_END',))
        payload=chart_event_payload(event,CHART_FIELDS,forming)
        with TemporaryDirectory() as tmp:
            store=CommodityCandleStore(database_url='',sqlite_path=Path(tmp)/'candles.sqlite3')
            builder=IGChartM5CandleBuilder(store)
            self.assertIsNone(builder.on_update('NAS100',payload,received_at=datetime(2026,11,30,23,49,tzinfo=UTC)))
            result=builder.on_update('NAS100',payload,received_at=datetime(2026,11,30,23,50,1,tzinfo=UTC))
            self.assertEqual(result.timestamp,start)
            self.assertEqual(store.completed_candles('NAS100',Timeframe.M5,10)[0].timestamp,start)

    def test_advancing_utm_keeps_end_time_contract(self):
        forming={}
        chart_event_payload(Update({'UTM':'1796082300000','CONS_END':'0'}),CHART_FIELDS,forming)
        result=chart_event_payload(Update({'UTM':'1796082600000','CONS_END':'1'},changed=('CONS_END',)),CHART_FIELDS,forming)
        self.assertNotIn('_observed_chart_open_utm',result)

    def test_last_tick_update_time_is_not_a_candle_open(self):
        forming={}
        utm='1796082599900'
        chart_event_payload(Update({'UTM':utm,'CONS_END':'0'}),CHART_FIELDS,forming)
        result=chart_event_payload(Update({'UTM':utm,'CONS_END':'1'},changed=('CONS_END',)),CHART_FIELDS,forming)
        self.assertNotIn('_observed_chart_open_utm',result)

    def test_retained_close_cannot_reuse_a_forming_timestamp(self):
        forming={}
        chart_event_payload(Update({'UTM':'1796082300000','CONS_END':'0'}),CHART_FIELDS,forming)
        self.assertIsNone(chart_event_payload(Update({'UTM':'1796082300000','CONS_END':'1'},changed=('BID_CLOSE',)),CHART_FIELDS,forming))

    def test_snapshot_is_not_observed_close(self):
        event=Update({'CONS_END':'1'},snapshot=True,changed=('CONS_END',))
        self.assertEqual(chart_completion_event(event),'SNAPSHOT_STATE')

    def test_forming_and_retained_flags_are_not_close_events(self):
        for value in ('0',None):
            self.assertEqual(chart_completion_event(Update({'CONS_END':value},changed=('CONS_END',))),'FORMING_CANDLE')
        self.assertEqual(chart_completion_event(Update({'CONS_END':'1'},changed=('UTM','BID_CLOSE'))),'RETAINED_COMPLETION_FLAG')

    def test_real_transition_only_persists_one_canonical_bar(self):
        at=datetime(2026,11,30,15,5,tzinfo=UTC)
        values={'UTM':str(int(at.timestamp()*1000)), 'CONS_END':'1'}
        for side,offset in (('BID',0),('OFR',2)):
            values.update({side+'_'+key:str(value+offset) for key,value in zip(('OPEN','HIGH','LOW','CLOSE'),(100,104,99,103))})
        events=[Update(values,snapshot=True,changed=tuple(values)),
                Update(values,changed=('CONS_END',)),
                Update(dict(values,UTM=str(int(at.timestamp()*1000)+300000)),changed=('UTM',))]
        with TemporaryDirectory() as tmp:
            store=CommodityCandleStore(database_url='',sqlite_path=Path(tmp)/'candles.sqlite3')
            builder=IGChartM5CandleBuilder(store)
            for event in events:
                if chart_completion_event(event)=='NEW_COMPLETION':
                    builder.on_update('NAS100',event.values,received_at=at)
            rows=store.completed_candles('NAS100',Timeframe.M5,10)
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0].timestamp,datetime(2026,11,30,15,tzinfo=UTC))
            self.assertEqual(rows[0].close,104)


if __name__=='__main__':unittest.main()
