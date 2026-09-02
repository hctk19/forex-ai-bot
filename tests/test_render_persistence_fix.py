from __future__ import annotations

from contextlib import contextmanager

from market_analyst import app
from market_analyst.commodity_store import CommodityCandleStore


def test_state_migration_copies_once_without_overwriting_disk_history(tmp_path):
    source = tmp_path / "source"
    destination = tmp_path / "disk"
    source.mkdir()
    destination.mkdir()
    (source / "market_analyst.db").write_bytes(b"old-local-state")
    (source / "sent_trade_journal.csv").write_text("new-journal", encoding="utf-8")
    (destination / "market_analyst.db").write_bytes(b"newer-disk-state")

    migrated = app._migrate_existing_state(source, destination)

    assert migrated == 1
    assert (destination / "market_analyst.db").read_bytes() == b"newer-disk-state"
    assert (destination / "sent_trade_journal.csv").read_text(encoding="utf-8") == "new-journal"


def test_missing_configured_persistent_mount_is_not_reported_as_persistent(
    tmp_path, monkeypatch, caplog,
):
    missing = tmp_path / "not-mounted"
    monkeypatch.setenv("V2_STATE_DIR", str(missing))
    monkeypatch.setenv("V2_PERSISTENT_STORAGE", "true")

    app._configure_default_state_dir()

    assert not missing.exists()
    assert app.os.environ["V2_PERSISTENT_STORAGE"] == "false"
    assert "PERSISTENT_STATE_MOUNT_MISSING" in caplog.text


def test_sqlite_on_configured_disk_reports_persistent(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("V2_PERSISTENT_STORAGE", "true")
    store = CommodityCandleStore(
        database_url="", sqlite_path=tmp_path / "commodity_candles.sqlite3",
    )

    status = store.status()

    assert status.backend == "sqlite"
    assert status.persistent is True
    assert status.reason == "OK"


def test_postgres_transient_failure_retries_before_persistent_sqlite_fallback(
    tmp_path, monkeypatch, caplog,
):
    monkeypatch.setenv("DATABASE_CONNECT_RETRIES", "3")
    monkeypatch.setattr("market_analyst.commodity_store.time.sleep", lambda _seconds: None)
    store = CommodityCandleStore(
        database_url="postgresql://unavailable",
        sqlite_path=tmp_path / "commodity_candles.sqlite3",
    )
    calls = 0

    @contextmanager
    def unavailable():
        nonlocal calls
        calls += 1
        raise ConnectionError("temporary")
        yield

    monkeypatch.setattr(store, "_postgres_connection", unavailable)

    assert store.backend == "sqlite"
    assert calls == 3
    assert "PERSISTENCE_POSTGRES_RETRY" in caplog.text
    assert "attempts=3" in caplog.text
