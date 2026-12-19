import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from market_analyst import phase3_entry as entry, phase3_lab as journal
from market_analyst.models import Candle, Timeframe


NOW = datetime(2026, 12, 9, 15, 10, 5, tzinfo=UTC)
SIGNAL = NOW.replace(second=0) - timedelta(minutes=5)


def candle(stamp, mark=100, *, high=101, low=99, close=100):
    return Candle(timestamp=stamp, open=mark, high=high, low=low, close=close)


def series_history():
    return {
        Timeframe.M5: [candle(SIGNAL - i * timedelta(minutes=5)) for i in reversed(range(64))],
        Timeframe.M15: [candle(SIGNAL - i * timedelta(minutes=15)) for i in reversed(range(1, 65))],
        Timeframe.H1: [candle(SIGNAL - i * timedelta(hours=1), 160-i,
                             high=161-i, low=159-i, close=160-i) for i in reversed(range(1, 65))],
    }


@pytest.mark.parametrize("symbol", ["EUR/USD", "XAU/USD", "WTI", "NAS100"])
def test_one_closed_event_per_family_uses_quality_as_evidence(symbol, monkeypatch):
    history = series_history()
    m5 = history[Timeframe.M5]
    if symbol == "EUR/USD":
        m5[-2] = candle(m5[-2].timestamp, 101, high=102, low=100.8, close=101)
        m5[-1] = candle(SIGNAL, 100.2, high=101, low=99.8, close=100.3)
    elif symbol == "XAU/USD":
        m5[-1] = candle(SIGNAL, 100.2, high=100.8, low=98.7, close=100.3)
    else:
        m5[-2] = candle(m5[-2].timestamp, 100, high=102, low=99.8, close=101.8)
        m5[-1] = candle(SIGNAL, 101.3, high=102, low=100.8, close=101.4)
    monkeypatch.setattr(entry, "_validated", lambda snapshot, now: (history, None))
    monkeypatch.setattr(entry, "opposing_targets", lambda *args: [110])
    result = entry.plan(SimpleNamespace(symbol=symbol), NOW)
    assert result["state"] == "TRIGGERED"
    assert result["side"] == "BUY"
    assert result["stop"] < m5[-1].low
    assert result["evidence"]["quality"]["m5_body"]["pass"] is False
    assert result["evidence"]["quality"]["m15_alignment"]["pass"] is False
    assert result["evidence"]["stop_invalidation"]
    if symbol == "XAU/USD":
        assert result["evidence"]["quality"]["h1_efficiency"]["comparison"] == "<="
        assert result["evidence"]["quality"]["h1_efficiency"]["pass"] is False


def proposal():
    return dict(state="TRIGGERED", evidence={"setup": "trend_pullback"}, side="BUY",
                stop=99.5, target=103, reference=100, atr=1, ready_at=NOW.replace(second=0))


def quote_at(stamp, ask=100.0):
    return dict(available=True, ask=ask, bid=ask-.01, spread=.01,
                delay_status="REALTIME", quote_at=stamp.isoformat())


def test_uses_executable_side_and_does_not_chase_failed_rr(monkeypatch):
    monkeypatch.setenv("V3_DEMO_EQUITY", "1000")
    monkeypatch.delenv("V3_PAPER_USD_TICK_SPECS", raising=False)
    draft = proposal()
    assert entry.execute(draft, "EUR/USD", {"entry_veto": True})[0]["reason"] == "BROKER_MARKET_CLOSED"
    assert entry.execute(draft, "EUR/USD", quote_at(SIGNAL))[0]["state"] == "WAIT_QUOTE"
    assert entry.execute(draft, "EUR/USD", quote_at(NOW, 102))[0]["reason"] == "REWARD_RISK_FAILED_AT_QUOTE"
    result, candidate = entry.execute(draft, "EUR/USD", quote_at(NOW))
    assert result["state"] == "SHADOW_OPEN"
    assert candidate.entry == 100 and candidate.stop == draft["stop"]


def test_maximum_risk_and_technical_data_veto(monkeypatch):
    monkeypatch.setenv("V3_PAPER_USD_TICK_SPECS",
                       '{"EUR/USD":{"tick_size":0.001,"usd_loss_per_tick_one_lot":1,"minimum_lot":1}}')
    monkeypatch.setenv("V3_DEMO_EQUITY", "1000")
    result, _ = entry.execute(proposal(), "EUR/USD", quote_at(NOW))
    assert result["reason"] == "MINIMUM_CONTRACT_STOP_EXCEEDS_PAPER_BUDGET"
    monkeypatch.setattr(entry, "_validated", lambda snapshot, now: (None, "STRATEGY_STALE_5m"))
    assert entry.plan(None, NOW)["reason"] == "STRATEGY_STALE_5m"


def test_pair_is_atomic_retries_quote_and_reuses_paper_outcome(tmp_path, monkeypatch):
    monkeypatch.setenv("V3_DEMO_EQUITY", "1000")
    monkeypatch.delenv("V3_PAPER_USD_TICK_SPECS", raising=False)
    result = proposal()
    monkeypatch.setattr(journal, "plan", lambda snapshot, now: result)
    monkeypatch.setattr(journal, "propose", lambda *a, **k: {
        "group": "forex", "reason": "V4_WAIT", "accepted": False, "side": "WAIT", "evidence": {}
    })
    monkeypatch.setattr(journal, "series_health", lambda *a, **k: {"continuity_closed_stamps": ["t"]})
    data = SimpleNamespace(symbol="EUR/USD", series={Timeframe.M5: SimpleNamespace(
        candles=[candle(SIGNAL)], provider="ig")})
    base = dict(paper_opened=False, side="WAIT", decision="WAIT", blockers=["TECHNICAL"])
    lab = journal.Phase3Lab(tmp_path / "main.sqlite3")
    monkeypatch.setattr(journal, "observed_quote", lambda *a: {})
    lab.evaluate(data, base, None, NOW)
    monkeypatch.setattr(journal, "observed_quote", lambda *a: quote_at(NOW + timedelta(seconds=5)))
    lab.evaluate(data, base, None, NOW + timedelta(seconds=5))
    lab.evaluate(data, base, None, NOW + timedelta(seconds=15))
    # The partially elapsed fill candle is not replayed as a complete post-entry bar.
    closed = candle(SIGNAL + timedelta(minutes=10), high=104, low=99.9, close=103.5)
    lab._observe(data.symbol, "ig", [closed], closed.timestamp + timedelta(minutes=5))
    report = lab.report(NOW)
    assert report["retained_pairs"] == 1
    assert report["families"]["forex"]["extra_closed"] == 1
    assert report["families"]["forex"]["extra_mean_r"] > 0
    with sqlite3.connect(lab.path) as db:
        pair = json.loads(db.execute("SELECT evidence FROM phase3_pairs").fetchone()[0])
        assert pair["baseline"]["blockers"] == ["TECHNICAL"]
        assert pair["v4_planner"]["reason"] == "V4_WAIT"
        assert db.execute("SELECT COUNT(*) FROM v3_paper_notifications").fetchone()[0] == 0
    # A later main opening for the same closed candle removes the extra label.
    lab.evaluate(data, dict(base, paper_opened=True), None, NOW + timedelta(seconds=20))
    assert lab.report(NOW)["families"]["forex"]["extra"] == 0
    assert not (tmp_path / "main.sqlite3").exists()


def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv(entry.FLAG, raising=False)
    assert not entry.enabled()
    monkeypatch.setenv(entry.FLAG, "true")
    assert entry.enabled()


def test_shadow_spread_trial_does_not_block_control(monkeypatch):
    monkeypatch.delenv("V3_PAPER_USD_TICK_SPECS", raising=False)
    monkeypatch.setenv("V3_DEMO_EQUITY", "1000")
    for limit, expected in (("0.15", True), ("0.01", False)):
        monkeypatch.setenv("V3_GROUP_FOREX_MAX_SPREAD_TO_STOP", limit)
        result, trade = entry.execute(proposal(), "EUR/USD", quote_at(NOW))
        assert trade and result["state"] == "SHADOW_OPEN"
        assert result["evidence"]["spread_stop_v1"]["keep"] is expected
