from datetime import UTC, datetime, timedelta

from market_analyst import app
from market_analyst.memory import AnalysisMemory


def _payload(*, trend=2, rr=1, symbol="XAU/USD"):
    return {
        "blockers": {"TREND_ALIGNMENT": trend, "MIN_RR": rr},
        "funnel": {
            "raw_buy": 2, "raw_sell": 1, "trend_pass": 1,
            "structure_pass": 1, "stop_pass": 1, "target_pass": 1,
            "rr_pass": 0, "quality_pass": 0,
        },
        "pipeline": {"ai_selected": 0, "trade_ai_approved": 0},
        "decisions": {"WAIT": 3},
        "priority_symbols": {
            symbol: {
                "direction": "BUY", "confidence": 69, "quality": "A+",
                "blocker": "MIN_RR", "reason": "RR yetersiz.",
            },
        },
        "near_misses": [{
            "symbol": symbol, "direction": "BUY", "confidence": 69,
            "quality": "A+", "blocker": "MIN_RR", "actual_rr": 1.3,
            "minimum_rr": 1.7,
        }],
        "ai_reviews": [{
            "symbol": symbol, "direction": "BUY",
            "candidate_confidence": 69, "quality": "A+",
            "web_status": "COMPLETED", "web_bias": "MIXED",
            "web_confidence": 62, "web_summary": "Güncel kaynaklar karışık.",
            "ai_verdict": "REJECT", "ai_confidence": 74,
            "ai_reason": "Giriş zamanlaması geç ve yakın direnç riski yüksek.",
            "final_blocker": "AI_REJECTED", "final_decision": "WAIT",
        }],
        "unavailable": {},
    }


def test_report_waits_for_complete_four_hour_window_and_persists(tmp_path):
    path = tmp_path / "state.db"
    memory = AnalysisMemory(path)
    start = datetime(2026, 9, 2, 0, 0, tzinfo=UTC)
    memory.record_no_signal_scan(
        start, assets=48, telegram_sent=0, payload=_payload(trend=2),
    )
    assert memory.prepare_no_signal_report(start + timedelta(hours=3, minutes=59)) is None

    # A restart must not lose the four-hour clock or accumulated evidence.
    memory = AnalysisMemory(path)
    end = start + timedelta(hours=4)
    memory.record_no_signal_scan(
        end, assets=48, telegram_sent=0, payload=_payload(trend=3),
    )
    summary = memory.prepare_no_signal_report(end)

    assert summary is not None
    assert summary["scan_count"] == 2
    assert summary["assets"] == 48
    assert summary["instrument_evaluations"] == 96
    assert summary["blockers"]["TREND_ALIGNMENT"] == 5
    assert summary["blockers"]["MIN_RR"] == 2
    assert summary["priority_symbols"]["XAU/USD"]["blocker"] == "MIN_RR"
    assert summary["ai_reviews"][0]["ai_verdict"] == "REJECT"
    assert summary["ai_reviews"][0]["occurrences"] == 2

    memory.mark_no_signal_report_sent(end)
    assert memory.prepare_no_signal_report(end + timedelta(minutes=5)) is None


def test_real_signal_resets_no_signal_window(tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    start = datetime(2026, 9, 2, 0, 0, tzinfo=UTC)
    memory.record_no_signal_scan(start, assets=48, telegram_sent=0, payload=_payload())
    signal_at = start + timedelta(hours=2)
    memory.record_no_signal_scan(
        signal_at, assets=48, telegram_sent=1, payload=_payload(),
    )
    assert memory.prepare_no_signal_report(start + timedelta(hours=4)) is None

    after_signal = start + timedelta(hours=4, minutes=5)
    memory.record_no_signal_scan(
        after_signal, assets=48, telegram_sent=0, payload=_payload(),
    )
    assert memory.prepare_no_signal_report(after_signal) is None
    assert memory.prepare_no_signal_report(after_signal + timedelta(hours=3)) is None


def test_report_text_explains_blockers_funnel_priorities_and_near_misses():
    start = datetime(2026, 9, 2, 0, 0, tzinfo=UTC)
    summary = {
        "window_started_at": start.isoformat(),
        "window_ended_at": (start + timedelta(hours=4)).isoformat(),
        "scan_count": 49, "assets": 48, "instrument_evaluations": 2352,
        "blockers": {"TREND_ALIGNMENT": 25, "EXECUTION_GATE": 10, "MIN_RR": 5},
        "funnel": {
            "raw_buy": 6, "raw_sell": 5, "trend_pass": 6,
            "structure_pass": 6, "stop_pass": 5, "target_pass": 5,
            "rr_pass": 0, "quality_pass": 0,
        },
        "pipeline": {"ai_selected": 0, "trade_ai_approved": 0},
        "priority_symbols": _payload()["priority_symbols"],
        "near_misses": _payload()["near_misses"],
        "ai_reviews": _payload()["ai_reviews"],
    }
    text = app._render_no_signal_report(summary)
    assert "4 SAATLİK SİNYAL YOK RAPORU" in text
    assert "2352 değerlendirme" in text
    assert "Zaman dilimleri aynı yönü doğrulamadı: 25" in text
    assert "SİNYAL HUNİSİ" in text
    assert "XAU/USD" in text
    assert "EN YAKIN ADAYLAR" in text
    assert "AI/WEB İNCELEME DETAYI" in text
    assert "Web: COMPLETED / MIXED %62" in text
    assert "AI: REJECT %74 | Son kapı: AI_REJECTED" in text
    assert "Giriş zamanlaması geç" in text
    assert "rastgele işlem üretmedi" in text


def test_successful_diagnostic_delivery_advances_window(monkeypatch, tmp_path):
    memory = AnalysisMemory(tmp_path / "state.db")
    start = datetime(2026, 9, 2, 0, 0, tzinfo=UTC)
    memory.record_no_signal_scan(start, assets=48, telegram_sent=0, payload=_payload())
    sent = []
    monkeypatch.setenv("NO_SIGNAL_REPORT_ENABLED", "true")
    monkeypatch.setenv("NO_SIGNAL_REPORT_INTERVAL_HOURS", "4")
    monkeypatch.setattr(app, "_notify", lambda text, **kwargs: sent.append(text) or True)

    due = start + timedelta(hours=4)
    assert app._maybe_send_no_signal_report(memory, due) is True
    assert len(sent) == 1
    assert app._maybe_send_no_signal_report(memory, due + timedelta(minutes=5)) is False
    assert len(sent) == 1
