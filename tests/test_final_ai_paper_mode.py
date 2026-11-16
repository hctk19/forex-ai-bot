"""The no-final-AI lane must never reach reviewers or Telegram."""
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from market_analyst import app
from market_analyst.models import Decision, SetupQuality

@pytest.mark.parametrize("decision", [Decision.BUY, Decision.SELL, Decision.WAIT])
def test_paper_finalization_never_calls_legacy_components(monkeypatch, decision):
    notify = Mock(side_effect=AssertionError("Telegram trade delivery forbidden"))
    monkeypatch.setattr(app, "_notify", notify)
    reviewer = Mock()
    researcher = Mock()
    counts = app._empty_scan_counts()
    qualities = {"A+": 0, "A": 0, "B": 0}
    pending = [{"analysis": SimpleNamespace(decision=decision, setup_quality=SetupQuality.A_PLUS)}]
    result = app._finalize_pending_analyses(
        pending, reviewer=reviewer, researcher=researcher,
        ai_required=True, web_required=True, memory=None, cooldown=None,
        counts=counts, quality_counts=qualities,
        paper_only_without_final_ai=True,
    )
    assert counts["WAIT"] == 1
    assert counts["BUY"] == counts["SELL"] == 0
    assert qualities["A+"] == 1
    assert result["deterministic_actionable"] == int(decision in {Decision.BUY, Decision.SELL})
    assert result["ai_selected"] == result["telegram_attempted"] == 0
    reviewer.review_candidate.assert_not_called()
    researcher.research_candidate.assert_not_called()
    notify.assert_not_called()

@pytest.mark.parametrize("configured,expected", [(None, "false"), ("false", "false"), ("true", "true")])
def test_main_defaults_final_approval_off_but_preserves_explicit_setting(monkeypatch, configured, expected):
    if configured is None:
        monkeypatch.delenv("FINAL_AI_APPROVAL_ENABLED", raising=False)
    else:
        monkeypatch.setenv("FINAL_AI_APPROVAL_ENABLED", configured)
    for name in ("_configure_logging", "_configure_default_state_dir", "_log_runtime_instance", "_log_telegram_status"):
        monkeypatch.setattr(app, name, lambda: None)
    class StartupObserved(Exception):
        pass
    def observe():
        import os
        assert os.environ["FINAL_AI_APPROVAL_ENABLED"] == expected
        raise StartupObserved
    monkeypatch.setattr(app, "_log_ai_status", observe)
    with pytest.raises(StartupObserved):
        app.main()
