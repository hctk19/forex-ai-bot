"""Isolated synthetic demo check. Never writes to the production trade journal."""
import argparse
from datetime import UTC, datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
from market_analyst.agents.core import Candidate
from market_analyst.agents.supervisor import review_candidate
from market_analyst.agents.runtime import PaperJournal

def run(*, notify=None):
    now = datetime.now(UTC)
    with tempfile.TemporaryDirectory(prefix="forex-v3-selftest-") as folder:
        journal = PaperJournal(Path(folder)/"isolated.db")
        candidate = Candidate(
            symbol="SELFTEST-SYNTHETIC", side="BUY", entry=100, stop=99, target=103,
            bid=99.99, ask=100.01, quote_age_seconds=0, regime="strong_trend",
            trend="bullish", atr=1, news_status="verified_clear",
            equity=1000, contract_value_per_price_unit=1, estimated_slippage=.02,
            quantity_step=.000001, minimum_quantity=.000001, maximum_quantity=10000,
            quantity_unit="DEMO_PRICE_UNIT", costs_verified=False, reference_only=True, confidence=74,
        )
        result = review_candidate(candidate)
        assert result["decision"] == "PAPER_CANDIDATE"
        assert not result["live_trading_allowed"] and not result["telegram_live_signal_allowed"]
        journal.record_review(result, now)
        assert journal.open(candidate, result, now, queue_notification=True)
        journal.consider_team_experiments(candidate, result, now)
        assert not journal.open(candidate, result, now, queue_notification=True)
        delivery = journal.deliver_notifications(
            notify or (lambda *args, **kwargs: True), now)
        assert delivery["sent"] == 1, "Synthetic TEST notification delivery failed"
        assert journal.deliver_notifications(lambda *args, **kwargs: False, now)["attempted"] == 0
        bar = SimpleNamespace(timestamp=now+timedelta(minutes=5), open=100.1,
                              high=104, low=100.1, close=103.2)
        journal.observe(candidate.symbol, (bar,), now+timedelta(minutes=10))
        metrics = journal.metrics()
        assert metrics["sample"] == 1 and metrics["open"] == 0
        assert journal.export_notebook().exists()
        from market_analyst.agents.lab import AgentLab
        lab = AgentLab(journal.path).report()
        assert lab["lanes"]["baseline"]["closed"] == 1
        assert lab["lanes"]["confidence_72"]["closed"] == 1
        assert lab["automatic_promotion"] is False
        return {"team_roles": len(result["collaboration"]["agents"]), "lab": lab,
                "agents_passed": len(result["findings"]), "supervisor": result["decision"],
                "notification": delivery, "tracking_closed": metrics["sample"],
                "isolated": True, "broker_orders": 0}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--telegram", action="store_true",
                        help="Send one clearly synthetic TEST notice to the configured chat")
    args = parser.parse_args()
    if args.telegram:
        from market_analyst.app import _notify
        result = run(notify=_notify)
    else:
        result = run()
    print("V3_SYNTHETIC_DEMO_SELFCHECK", result)

if __name__ == "__main__":
    main()
