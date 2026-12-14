"""Timestamps at the end of a day must be storable on every SQLite build.

Some SQLite builds round ``23:59:59.999999`` up to the next day inside
``date()``. A CHECK that compares ``date(<full timestamp>)`` with the stored date
then rejects a valid value.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from glassbox.store import Database
from glassbox.store import database as database_module
from glassbox.store.repository import Repository
from tests.store.test_database import STORE_ROOT, _create_post_006_database
from tests.store.test_schema import (
    CHILD_SPAN_ID,
    SPAN_ID,
    _counterfactual_result_row,
    _counterfactual_run_row,
    _insert_row,
    _insert_trace,
    _seed_drift,
    _valid_row,
)

LAST_INSTANT = "2026-09-07T23:59:59.999999Z"
_REAL_DATES = sqlite3.connect(":memory:", check_same_thread=False)


def _rounding_date(value: str) -> str | None:
    """Behave like a build whose date() rounds to the nearest millisecond."""
    if "T" in value:
        parsed = datetime.fromisoformat(value.removesuffix("Z"))
        return (parsed + timedelta(microseconds=500)).date().isoformat()
    return str_or_none(_REAL_DATES.execute("SELECT date(?)", (value,)).fetchone()[0])


def str_or_none(value: object) -> str | None:
    return None if value is None else str(value)


def test_no_constraint_passes_a_full_timestamp_to_date(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "current.sqlite3")
    offenders = [
        row["name"]
        for row in database.connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"
        )
        if re.search(r"\bdate\((?!substr\()", row["sql"])
    ]
    database.close()
    assert offenders == []


def test_last_instant_of_a_day_is_stored_when_date_rounds_up(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "rounding.sqlite3")
    database.connection.create_function("date", 1, _rounding_date, deterministic=True)
    _insert_row(
        database.connection, "traces", _valid_row("traces") | {"started_at": LAST_INSTANT}
    )
    _insert_row(
        database.connection, "decisions", _valid_row("decisions") | {"decided_at": LAST_INSTANT}
    )
    assert database.connection.execute("SELECT decided_at FROM decisions").fetchone()[0] == (
        LAST_INSTANT
    )
    database.close()


@pytest.mark.parametrize("impossible", ["2026-02-30T12:00:00Z", "2025-02-29T00:00:00Z"])
def test_impossible_calendar_dates_are_still_rejected(tmp_path: Path, impossible: str) -> None:
    database = Database.open(tmp_path / "calendar.sqlite3")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(
            database.connection, "traces", _valid_row("traces") | {"started_at": impossible}
        )
    database.close()


def _create_seeded_release_010(path: Path) -> None:
    """Build the previously released schema with at least one row in every table."""
    _create_post_006_database(path)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.row_factory = sqlite3.Row
    for name in (
        "007_counterfactual_prompts.sql",
        "008_counterfactual_outcome_status.sql",
        "009_counterfactual_execution_mode.sql",
        "010_discord_deliveries.sql",
    ):
        connection.executescript((STORE_ROOT / "migrations" / name).read_text())
    _insert_trace(connection)
    _insert_row(connection, "spans", _valid_row("spans"))
    _insert_row(
        connection, "spans",
        _valid_row("spans") | {"span_id": CHILD_SPAN_ID, "parent_span_id": SPAN_ID},
    )
    for table in ("decisions", "evidence", "overrides", "outcomes", "eval_runs",
                  "eval_results", "feedback"):
        _insert_row(connection, table, _valid_row(table))
    _insert_row(connection, "counterfactual_runs", _counterfactual_run_row())
    _insert_row(connection, "counterfactual_results", _counterfactual_result_row())
    writer = Database(connection)
    _, run_id = _seed_drift(writer)
    Repository(writer).claim_discord_delivery(
        run_id, "d" * 64, now=datetime(2026, 9, 8, tzinfo=UTC)
    )
    connection.close()


def _contents(path: Path) -> dict[str, list[tuple[object, ...]]]:
    connection = sqlite3.connect(path)
    tables = [
        name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
    ]
    rows = {
        name: connection.execute(f"SELECT rowid, * FROM {name} ORDER BY rowid").fetchall()
        for name in tables
    }
    connection.close()
    return rows


def _schema(path: Path) -> dict[str, str]:
    connection = sqlite3.connect(path)
    objects = dict(connection.execute("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL"))
    connection.close()
    return objects


def test_upgrade_keeps_every_row_index_and_trigger(tmp_path: Path) -> None:
    path = tmp_path / "release-010.sqlite3"
    _create_seeded_release_010(path)
    rows_before = _contents(path)
    objects_before = set(_schema(path))
    assert all(rows_before.values()), "every table must be seeded"

    Database.open(path).close()

    assert _contents(path) == rows_before
    assert set(_schema(path)) == objects_before
    reader = Database.open_read_only(path)
    assert reader.connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert reader.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    reader.close()
    upgraded = Database.open(path)
    assert upgraded.connection.execute("PRAGMA legacy_alter_table").fetchone()[0] == 0
    assert upgraded.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.IntegrityError):
        upgraded.connection.execute("DELETE FROM counterfactual_runs")
    upgraded.close()


def test_failed_upgrade_leaves_the_previous_release_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "release-010.sqlite3"
    _create_seeded_release_010(path)
    rows_before, schema_before = _contents(path), _schema(path)
    execute = database_module._execute_schema_statements
    applied = 0

    def fail_after_drops(connection: sqlite3.Connection, schema_sql: str) -> None:
        nonlocal applied
        execute(connection, schema_sql)
        if "date(substr(decided_at" in schema_sql:
            applied += 1
            if applied == 2:  # tables rebuilt, copied and dropped; nothing committed
                raise RuntimeError("injected 011 failure")

    # Resolve cached fingerprints before injecting a failure in the actual migration.
    database_module._current_schema_objects()
    monkeypatch.setattr(database_module, "_execute_schema_statements", fail_after_drops)
    with pytest.raises(RuntimeError, match="injected 011 failure"):
        Database.open(path)

    assert _schema(path) == schema_before
    assert _contents(path) == rows_before
