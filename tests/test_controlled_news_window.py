from datetime import UTC, datetime, timedelta

from market_analyst.context import CalendarEvent, assess_context


NOW = datetime(2026, 8, 31, 4, 0, tzinfo=UTC)


def _event(minutes: int) -> CalendarEvent:
    return CalendarEvent(
        "US CPI", NOW + timedelta(minutes=minutes), "high", ("USD",),
    )


def test_default_news_window_is_20_minutes_before_and_15_after(monkeypatch):
    monkeypatch.delenv("NEWS_BLOCK_BEFORE_MIN", raising=False)
    monkeypatch.delenv("NEWS_BLOCK_AFTER_MIN", raising=False)

    assert assess_context("EUR/USD", (_event(20),), now=NOW).has_high_impact_event
    assert not assess_context("EUR/USD", (_event(21),), now=NOW).has_high_impact_event
    assert assess_context("EUR/USD", (_event(-15),), now=NOW).has_high_impact_event
    assert not assess_context("EUR/USD", (_event(-16),), now=NOW).has_high_impact_event


def test_news_window_remains_environment_configurable(monkeypatch):
    monkeypatch.setenv("NEWS_BLOCK_BEFORE_MIN", "30")
    monkeypatch.setenv("NEWS_BLOCK_AFTER_MIN", "10")

    assert assess_context("EUR/USD", (_event(25),), now=NOW).has_high_impact_event
    assert not assess_context("EUR/USD", (_event(-11),), now=NOW).has_high_impact_event


def test_low_impact_event_never_becomes_a_hard_block():
    event = CalendarEvent(
        "Minor release", NOW + timedelta(minutes=5), "low", ("USD",),
    )

    assert not assess_context("EUR/USD", (event,), now=NOW).has_high_impact_event
