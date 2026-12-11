import os
import time
from pathlib import Path

import duckdb
import pytest

from cleanroom.adapters.duckdb import DuckDBEngineAdapter


def write_rows(adapter: DuckDBEngineAdapter, values: list[int]) -> None:
    connection = adapter._connect(adapter.db_path)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER)")
        connection.execute("DELETE FROM events")
        for value in values:
            connection.execute("INSERT INTO events VALUES (?)", [value])
    finally:
        connection.close()


def count_rows(adapter: DuckDBEngineAdapter) -> int:
    return int(adapter.execute_readonly("SELECT count(*) AS count FROM events")[0]["count"])


def test_provision_applies_hardened_configuration(tmp_path: Path) -> None:
    adapter = DuckDBEngineAdapter(tmp_path, memory_mb=128, threads=1)
    state = adapter.provision()

    assert state.ready is True
    rows = adapter.execute_readonly(
        """
        SELECT name, value FROM duckdb_settings()
        WHERE name IN (
            'enable_external_access',
            'autoload_known_extensions',
            'autoinstall_known_extensions',
            'lock_configuration'
        )
        """
    )
    settings = {row["name"]: str(row["value"]).lower() for row in rows}
    assert settings["enable_external_access"] == "false"
    assert settings["autoload_known_extensions"] == "false"
    assert settings["autoinstall_known_extensions"] == "false"
    assert settings["lock_configuration"] == "true"


def test_external_access_is_blocked(tmp_path: Path) -> None:
    csv_path = tmp_path / "input.csv"
    csv_path.write_text("id\n1\n", encoding="utf-8")
    adapter = DuckDBEngineAdapter(tmp_path)
    adapter.provision()

    with pytest.raises(duckdb.Error):
        adapter.execute_readonly(f"SELECT * FROM read_csv('{csv_path}')")


def test_configuration_is_locked(tmp_path: Path) -> None:
    adapter = DuckDBEngineAdapter(tmp_path)
    adapter.provision()

    connection = adapter._connect(adapter.db_path)
    try:
        with pytest.raises(duckdb.Error):
            connection.execute("SET threads = 2")
    finally:
        connection.close()


def test_execute_readonly_rejects_non_query_sql(tmp_path: Path) -> None:
    adapter = DuckDBEngineAdapter(tmp_path)
    adapter.provision()

    with pytest.raises(ValueError, match="only SQL queries"):
        adapter.execute_readonly("CREATE TABLE blocked (id INTEGER)")


def test_checkpoint_restore_reset_and_teardown(tmp_path: Path) -> None:
    adapter = DuckDBEngineAdapter(tmp_path)
    adapter.provision()

    write_rows(adapter, [1])
    checkpoint = adapter.checkpoint("initial")
    assert checkpoint.path.exists()

    write_rows(adapter, [1, 2])
    assert count_rows(adapter) == 2

    adapter.restore("initial")
    assert count_rows(adapter) == 1

    adapter.reset()
    with pytest.raises(duckdb.Error):
        count_rows(adapter)

    adapter.teardown()
    assert not adapter.root.exists()


def test_checkpoint_names_reject_path_traversal(tmp_path: Path) -> None:
    adapter = DuckDBEngineAdapter(tmp_path)
    adapter.provision()

    with pytest.raises(ValueError, match="Invalid checkpoint name"):
        adapter.checkpoint("../escape")


def test_sweep_orphans_removes_only_stale_matching_state(tmp_path: Path) -> None:
    adapter = DuckDBEngineAdapter(tmp_path)
    stale_dir = tmp_path / "sandbox-stale"
    fresh_dir = tmp_path / "sandbox-fresh"
    other_dir = tmp_path / "other-stale"
    stale_file = tmp_path / "sandbox-file.duckdb"
    for path in (stale_dir, fresh_dir, other_dir):
        path.mkdir()
    stale_file.write_text("stale", encoding="utf-8")

    old = time.time() - 4000
    os.utime(stale_dir, (old, old))
    os.utime(other_dir, (old, old))
    os.utime(stale_file, (old, old))

    removed = adapter.sweep_orphans("sandbox-", 60)

    assert str(stale_dir) in removed
    assert str(stale_file) in removed
    assert str(fresh_dir) not in removed
    assert str(other_dir) not in removed
    assert not stale_dir.exists()
    assert not stale_file.exists()
    assert fresh_dir.exists()
    assert other_dir.exists()
