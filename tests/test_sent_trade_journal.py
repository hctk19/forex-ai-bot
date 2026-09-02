from __future__ import annotations

import csv
from datetime import UTC, datetime

from market_analyst.memory import AnalysisMemory
from market_analyst.models import (
    ConfidenceBreakdown,
    Decision,
    MarketAnalysis,
    MarketRegime,
    SetupQuality,
    TradeIdea,
)


def _analysis(now: datetime, *, forced: bool = True) -> MarketAnalysis:
    return MarketAnalysis(
        "EUR/SEK", now, Decision.BUY, 62, MarketRegime.STRONG_TREND,
        ConfidenceBreakdown(70, 50, 50, 60, 80, 70), "journal test",
        trade_idea=TradeIdea(
            11.12888, 11.12939, 11.12337, (11.14502,), "test",
            reference_price=11.12913, reference_price_source="M5 close",
        ),
        setup_quality=SetupQuality.A,
        review_context={"forced_daily_quota": forced},
    )


def _read(path):
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def test_journal_contains_only_confirmed_telegram_signals(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    now = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)

    sent = _analysis(now)
    sent_id = memory.record(sent)
    memory.register_pending_signal(sent_id, sent)
    memory.record_delivery(sent_id, attempted=True, sent=True, sent_at=now)

    unsent = _analysis(now, forced=False)
    unsent_id = memory.record(unsent)
    memory.register_pending_signal(unsent_id, unsent)
    memory.record_delivery(
        unsent_id, attempted=True, sent=False, error_type="TIMEOUT",
    )

    journal = memory.export_sent_trade_journal()
    rows = _read(journal)
    assert len(rows) == 1
    assert rows[0]["sinyal_id"] == sent_id
    assert rows[0]["sembol"] == "EUR/SEK"
    assert rows[0]["zorunlu_kota_sinyali"] == "EVET"
    assert rows[0]["nihai_sonuc"] == "BEKLIYOR"


def test_journal_preserves_manual_execution_fields_during_refresh(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    now = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
    analysis = _analysis(now)
    analysis_id = memory.record(analysis)
    memory.register_pending_signal(analysis_id, analysis)
    memory.record_delivery(analysis_id, attempted=True, sent=True, sent_at=now)
    journal = memory.export_sent_trade_journal()

    rows = _read(journal)
    rows[0]["gercek_islem_acildi"] = "EVET"
    rows[0]["gercek_lot"] = "0.01"
    rows[0]["gercek_pnl_usd"] = "-12.50"
    rows[0]["bakiye_usd"] = "250"
    with journal.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)

    memory.record_signal_snapshot(
        analysis_id, "4h", price=11.12337,
        max_favorable_excursion=0.001, max_adverse_excursion=0.006,
        tp1_hit=False, tp2_hit=False, sl_hit=True, outcome="LOSS",
    )
    memory.record_outcome(analysis_id, "LOSS", -1.0)
    memory.export_sent_trade_journal()

    refreshed = _read(journal)[0]
    assert refreshed["sonuc_4s"] == "LOSS"
    assert refreshed["nihai_sonuc"] == "LOSS"
    assert refreshed["gercek_islem_acildi"] == "EVET"
    assert refreshed["gercek_lot"] == "0.01"
    assert refreshed["gercek_pnl_usd"] == "-12.50"
    assert refreshed["bakiye_usd"] == "250"
