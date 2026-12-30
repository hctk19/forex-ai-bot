from datetime import UTC,datetime,timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock
import numpy as np
import pandas as pd
from market_analyst.v68_quotes import sample
from market_analyst.v68_models import signals,cost_band


class TestResearch(TestCase):
    def test_one_sampler_call_before_decision(self):
        now=datetime.now(UTC)
        cache=Mock()
        provider=SimpleNamespace(_paper_quote_cache=cache)
        feeds={s:("ig",[],{},[]) for s in range(48)}
        def read(p,s,t):
            cache.quote.assert_called_once()
            if s==1:
                return {"entry_veto":True}
            return dict(available=True,delay_status="DELAYED" if s==2 else "REALTIME",
                        bid=10,ask=11,quote_at=(t-timedelta(seconds=31 if s==3 else 1)).isoformat())
        stamp,c=sample(provider,{s:s for s in feeds},feeds,read,lambda:now)
        self.assertEqual(stamp,now)
        self.assertEqual(c["fresh"],45)
        self.assertTrue(feeds[1][2]["entry_veto"])
        self.assertFalse(feeds[2][2] or feeds[3][2])

    def test_failure_does_not_reuse_previous(self):
        cache=Mock()
        cache.quote.side_effect=RuntimeError()
        f={"X":("ig",[],{"available":True},[])}
        _,c=sample(SimpleNamespace(_paper_quote_cache=cache),{"X":1},f,lambda *_:{})
        self.assertFalse(f["X"][2])
        self.assertEqual(c["batch_failed"],1)

    def test_future_does_not_change_signals(self):
        c=100+np.sin(np.arange(150)*.2)
        for m in (1,4):
            d=pd.DataFrame(dict(open=c,close=c,low=c-.1,high=c+.1),
                           index=pd.date_range('2022-01-01',periods=len(c),freq=f'{m}h',tz="UTC"))
            pd.testing.assert_frame_equal(signals(d,m).iloc[:90],signals(d.iloc[:90],m))

    def test_cost_bands(self):
        self.assertEqual([cost_band(s,1) for s in [0,.075,.15,.2]],["INVALID","LOW","MEDIUM","HIGH"])
