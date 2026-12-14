from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from glassbox.store import Database
from glassbox.store.database import TimestampMigrationError, _released_007_schema_objects
from glassbox.store.repository import (
    DriftBaselineInsert,
    DriftResultInsert,
    DriftRunInsert,
    Repository,
)

STORE_ROOT = Path(__file__).parents[2] / "glassbox" / "store"


@pytest.mark.parametrize(
    "changes",
    [
        {"delivery_id": "invalid"},
        {"destination_hash": "A" * 64},
        {"attempt_number": 0},
        {"attempt_number": 1.5},
        {"status": "unknown"},
        {"error_category": "http_429"},
        {"status": "delivered"},
        {"status": "failed", "finalized_at": "2026-10-24T12:00:00Z"},
        {"status": "failed", "error_category": "secret", "finalized_at": "2026-10-24T12:00:00Z"},
        {"created_at": "2026-10-24T12:00:00+00:00"},
        {"created_at": "2026-10-24T12:00:00.000Z"},
        {"status": "delivered", "finalized_at": "2026-10-24T11:59:59Z"},
        {
            "status": "delivered",
            "created_at": "2026-10-24T12:00:00.000002Z",
            "finalized_at": "2026-10-24T12:00:00.000001Z",
        },
        {"status": "delivered", "finalized_at": "2026-10-24T12:00:00+00:00"},
    ],
)
def test_discord_schema_rejects_invalid_delivery_rows(
    tmp_path: Path, changes: dict[str, object]
) -> None:
    from tests.store.test_repository import _stored_drift_run

    database = Database.open(tmp_path / "discord.sqlite3")
    run = _stored_drift_run(Repository(database))
    row = {
        "delivery_id": "01ARZ3NDEKTSV4RRFFQ69G5FF0",
        "drift_run_id": run.drift_run_id,
        "destination_hash": "a" * 64,
        "attempt_number": 1,
        "status": "pending",
        "error_category": None,
        "created_at": "2026-10-24T12:00:00Z",
        "finalized_at": None,
    }
    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(database.connection, "discord_deliveries", row | changes)
    database.close()


@pytest.mark.parametrize("status,error", [("pending", None), ("delivered", None)])
def test_discord_schema_allows_only_one_pending_or_delivered(
    tmp_path: Path, status: str, error: str | None
) -> None:
    from tests.store.test_repository import _stored_drift_run

    database = Database.open(tmp_path / "discord.sqlite3")
    run = _stored_drift_run(Repository(database))
    row = {
        "delivery_id": "01ARZ3NDEKTSV4RRFFQ69G5FF0",
        "drift_run_id": run.drift_run_id,
        "destination_hash": "a" * 64,
        "attempt_number": 1,
        "status": status,
        "error_category": error,
        "created_at": "2026-10-24T12:00:00Z",
        "finalized_at": "2026-10-24T12:00:00Z" if status == "delivered" else None,
    }
    _insert_row(database.connection, "discord_deliveries", row)
    database.connection.commit()
    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(
            database.connection,
            "discord_deliveries",
            row
            | {
                "delivery_id": "01ARZ3NDEKTSV4RRFFQ69G5FF1",
                "attempt_number": 2,
            },
        )
    database.close()


@pytest.mark.parametrize("conflict", ["delivered_status", "rowid"])
def test_discord_update_or_replace_cannot_delete_delivered_history(
    tmp_path: Path,
    conflict: str,
) -> None:
    from tests.store.test_repository import _stored_drift_run

    database = Database.open(tmp_path / "discord-replace.sqlite3")
    repository = Repository(database)
    run = _stored_drift_run(repository)
    now = datetime(2026, 10, 24, 12, tzinfo=UTC)
    delivered = repository.claim_discord_delivery(run.drift_run_id, "a" * 64, now=now).delivery
    assert delivered is not None
    repository.finalize_discord_delivery(
        delivered.delivery_id,
        status="delivered",
        error_category=None,
        finalized_at=now,
    )
    pending_id = "01ARZ3NDEKTSV4RRFFQ69G5FF1"
    _insert_row(
        database.connection,
        "discord_deliveries",
        {
            "delivery_id": pending_id,
            "drift_run_id": run.drift_run_id,
            "destination_hash": "a" * 64,
            "attempt_number": 2,
            "status": "pending",
            "error_category": None,
            "created_at": "2026-10-24T12:00:00Z",
            "finalized_at": None,
        },
    )
    database.connection.commit()
    original_rows = [
        tuple(row)
        for row in database.connection.execute(
            "SELECT rowid,* FROM discord_deliveries ORDER BY attempt_number",
        )
    ]
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        if conflict == "rowid":
            database.connection.execute(
                "UPDATE OR REPLACE discord_deliveries SET rowid=?,status='failed',"
                "error_category='transport_error',finalized_at=? WHERE delivery_id=?",
                (original_rows[0][0], "2026-10-24T12:00:01Z", pending_id),
            )
        else:
            database.connection.execute(
                "UPDATE OR REPLACE discord_deliveries SET status='delivered',finalized_at=? "
                "WHERE delivery_id=?",
                ("2026-10-24T12:00:01Z", pending_id),
            )
    database.connection.rollback()
    assert [
        tuple(row)
        for row in database.connection.execute(
            "SELECT rowid,* FROM discord_deliveries ORDER BY attempt_number",
        )
    ] == original_rows
    assert [
        tuple(row)
        for row in database.connection.execute(
            "SELECT delivery_id,attempt_number,status FROM discord_deliveries "
            "ORDER BY attempt_number",
        )
    ] == [(delivered.delivery_id, 1, "delivered"), (pending_id, 2, "pending")]
    # A delivered sibling still permits legal failed finalization of this attempt.
    assert (
        repository.finalize_discord_delivery(
            pending_id,
            status="failed",
            error_category="transport_error",
            finalized_at=now + timedelta(seconds=1),
        ).status
        == "failed"
    )
    database.close()


def test_discord_insert_or_replace_rowid_cannot_delete_delivered_history(tmp_path: Path) -> None:
    from tests.store.test_repository import _stored_drift_run

    database = Database.open(tmp_path / "discord-insert-replace.sqlite3")
    repository = Repository(database)
    run = _stored_drift_run(repository)
    now = datetime(2026, 10, 24, 12, tzinfo=UTC)
    delivery = repository.claim_discord_delivery(run.drift_run_id, "a" * 64, now=now).delivery
    assert delivery is not None
    repository.finalize_discord_delivery(
        delivery.delivery_id,
        status="delivered",
        error_category=None,
        finalized_at=now,
    )
    original = tuple(
        database.connection.execute("SELECT rowid,* FROM discord_deliveries").fetchone()
    )
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        database.connection.execute(
            "INSERT OR REPLACE INTO discord_deliveries "
            "(rowid,delivery_id,drift_run_id,destination_hash,attempt_number,status,created_at) "
            "VALUES (?,?,?,?,1,'pending',?)",
            (
                original[0],
                "01ARZ3NDEKTSV4RRFFQ69G5FF1",
                run.drift_run_id,
                "b" * 64,
                "2026-10-24T12:00:00Z",
            ),
        )
    database.connection.rollback()
    assert [
        tuple(row)
        for row in database.connection.execute(
            "SELECT rowid,* FROM discord_deliveries",
        )
    ] == [original]
    database.close()


TRACE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
SPAN_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
CHILD_SPAN_ID = "01ARZ3NDEKTSV4RRFFQ69G5FB2"
DECISION_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAX"
OVERRIDE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAY"
SUPERSEDING_OVERRIDE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FB3"
OUTCOME_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAZ"
EVAL_RUN_ID = "01ARZ3NDEKTSV4RRFFQ69G5FB0"
EVAL_RESULT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FB1"
FEEDBACK_ID = "01ARZ3NDEKTSV4RRFFQ69G5FB8"
JUDGE_EVAL_RUN_ID_A = "01ARZ3NDEKTSV4RRFFQ69G5FC2"
JUDGE_EVAL_RUN_ID_B = "01ARZ3NDEKTSV4RRFFQ69G5FC3"
JUDGE_EVAL_RUN_ID_C = "01ARZ3NDEKTSV4RRFFQ69G5FC4"
JUDGE_EVAL_RESULT_ID = "01ARZ3NDEKTSV4RRFFQ69G5FC5"
JUDGE_EVAL_RESULT_ID_INVALID = "01ARZ3NDEKTSV4RRFFQ69G5FC6"
JUDGE_EVAL_RESULT_ID_MISSING_DECISION = "01ARZ3NDEKTSV4RRFFQ69G5FC7"
MISSING_DECISION_ID = "01ARZ3NDEKTSV4RRFFQ69G5FZZ"
TIMESTAMP = "2026-08-22T14:30:45.123Z"
INVALID_TIMESTAMP = "2026-02-30T14:30:45Z"


def _counterfactual_run_row() -> dict[str, object]:
    return {
        "run_id": EVAL_RUN_ID, "created_at": TIMESTAMP, "as_of": TIMESTAMP,
        "decided_since": TIMESTAMP, "provider": "openai", "model": "model",
        "base_url": "https://api.openai.com/v1", "prompt_version": "v1",
        "prompt_hash": "a" * 64, "outcome_policy_version": "v2",
        "outcome_policy_hash": "b" * 64, "selected_count": 1,
        "succeeded_count": 1, "failed_count": 0, "remote_egress_confirmed": 1,
    }


def _counterfactual_result_row() -> dict[str, object]:
    return {
        "result_id": EVAL_RESULT_ID, "run_id": EVAL_RUN_ID, "decision_id": DECISION_ID,
        "selected_order": 0, "created_at": TIMESTAMP, "snapshot_facts_json": "{}",
        "capture_references_json": "{}", "source_model_provenance_json": "{}",
        "model_parity": "unknown", "input_hash": "c" * 64,
        "original_recommendation_json": "{}", "original_rationale": "original",
        "hypothetical_recommendation_json": "{}", "hypothetical_rationale": "variant",
        "failure_code": None, "outcome_id": None, "outcome_label": None,
    }


def test_counterfactual_execution_mode_migrates_legacy_rows_as_offline(tmp_path: Path) -> None:
    path = tmp_path / "legacy-008.sqlite3"
    connection = sqlite3.connect(path)
    try:
        for statement in _released_007_schema_objects().values():
            connection.execute(statement)
        connection.executescript((
            STORE_ROOT / "migrations" / "008_counterfactual_outcome_status.sql"
        ).read_text())
        _insert_row(connection, "counterfactual_runs", _counterfactual_run_row())
        connection.commit()
    finally:
        connection.close()
    database = Database.open(path)
    try:
        assert database.connection.execute(
            "SELECT execution_mode FROM counterfactual_runs"
        ).fetchone()[0] == "offline"
    finally:
        database.close()


def test_counterfactual_execution_mode_rejects_invalid_sql_value(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "execution-mode.sqlite3")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_row(database.connection, "counterfactual_runs", _counterfactual_run_row() | {
                "execution_mode": "batch",
            })
    finally:
        database.close()


def test_counterfactual_schema_rejects_replacing_an_empty_run(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "immutable-run.sqlite3")
    connection = database.connection
    try:
        row = _counterfactual_run_row() | {
            "selected_count": 0, "succeeded_count": 0, "failed_count": 0,
        }
        _insert_row(connection, "counterfactual_runs", row)
        connection.commit()
        original = tuple(connection.execute("SELECT * FROM counterfactual_runs").fetchone())
        replacement = row | {"provider": "rewritten-provider"}
        columns = ", ".join(replacement)
        placeholders = ", ".join("?" for _ in replacement)
        assert connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                f"INSERT OR REPLACE INTO counterfactual_runs ({columns}) "
                f"VALUES ({placeholders})", tuple(replacement.values()),
            )
        assert tuple(connection.execute("SELECT * FROM counterfactual_runs").fetchone()) == original
    finally:
        database.close()


@pytest.mark.parametrize("conflict", ["result_id", "decision_id", "selected_order"])
def test_counterfactual_schema_rejects_replacing_existing_result(
    tmp_path: Path, conflict: str,
) -> None:
    database = Database.open(tmp_path / "immutable-result.sqlite3")
    connection = database.connection
    try:
        _insert_decision(connection)
        alternate_id = JUDGE_EVAL_RESULT_ID_INVALID
        _insert_row(connection, "decisions", _valid_row("decisions") | {
            "decision_id": alternate_id,
        })
        _insert_row(connection, "counterfactual_runs", _counterfactual_run_row())
        row = _counterfactual_result_row()
        _insert_row(connection, "counterfactual_results", row)
        connection.commit()
        original = tuple(connection.execute("SELECT * FROM counterfactual_results").fetchone())
        replacement = row | {"hypothetical_rationale": "rewritten rationale"}
        if conflict == "decision_id":
            replacement |= {"result_id": JUDGE_EVAL_RESULT_ID, "selected_order": 1}
        elif conflict == "selected_order":
            replacement |= {"result_id": JUDGE_EVAL_RESULT_ID, "decision_id": alternate_id}
        columns = ", ".join(replacement)
        placeholders = ", ".join("?" for _ in replacement)
        assert connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                f"INSERT OR REPLACE INTO counterfactual_results ({columns}) "
                f"VALUES ({placeholders})", tuple(replacement.values()),
            )
        assert tuple(connection.execute(
            "SELECT * FROM counterfactual_results"
        ).fetchone()) == original
    finally:
        database.close()


@pytest.mark.parametrize("changes", [
    {"run_id": "bad"}, {"provider": " "}, {"model": ""}, {"prompt_hash": "short"},
    {"outcome_policy_hash": "g" * 64}, {"created_at": "2026-08-22T14:30:45+00:00"},
    {"as_of": "2026-08-22T14:30:45.000Z"}, {"decided_since": "2026-08-22"},
    {"selected_count": -1}, {"succeeded_count": 0}, {"failed_count": 0.5},
    {"remote_egress_confirmed": 2},
])
def test_counterfactual_schema_rejects_invalid_run_shapes(
    tmp_path: Path, changes: dict[str, object],
) -> None:
    database = Database.open(tmp_path / "counterfactual.sqlite3")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_row(
                database.connection, "counterfactual_runs", _counterfactual_run_row() | changes,
            )
    finally:
        database.close()


@pytest.mark.parametrize("changes", [
    {"model_parity": "maybe"}, {"selected_order": -1}, {"selected_order": 0.5},
    {"snapshot_facts_json": "{bad}"}, {"capture_references_json": '{ "x": 1 }'},
    {"input_hash": None}, {"input_hash": "D" * 64}, {"hypothetical_rationale": None},
    {"hypothetical_rationale": " "}, {"hypothetical_recommendation_json": None},
    {"failure_code": "timeout"}, {"outcome_label": "tp"}, {"outcome_label": "other"},
    {"created_at": "2026-08-22T14:30:45+00:00"},
    {"outcome_status": "labelled"},
    {"outcome_status": "case_failed"},
])
def test_counterfactual_schema_rejects_invalid_result_shapes(
    tmp_path: Path, changes: dict[str, object],
) -> None:
    database = Database.open(tmp_path / "counterfactual.sqlite3")
    try:
        _insert_decision(database.connection)
        _insert_row(database.connection, "counterfactual_runs", _counterfactual_run_row())
        with pytest.raises(sqlite3.IntegrityError):
            _insert_row(database.connection, "counterfactual_results",
                        _counterfactual_result_row() | changes)
    finally:
        database.close()


def _insert_trace(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        INSERT INTO traces (trace_id, agent_name, agent_version, started_at, status, environment)
        VALUES (?, 'agent', 'version', ?, 'ok', 'dev')
        """,
        (TRACE_ID, TIMESTAMP),
    )


def _insert_decision(connection: sqlite3.Connection) -> None:
    _insert_trace(connection)
    connection.execute(
        """
        INSERT INTO decisions (
            decision_id, trace_id, agent_name, agent_version, entity_type, entity_id,
            decision_type, recommendation, rationale, rationale_citations, confidence,
            alternatives_considered, decided_at
        ) VALUES (?, ?, 'agent', 'version', 'sku_dc', 'sku-1', 'flag_exception',
                  '{}', 'reason', '[]', 0.5, '[]', ?)
        """,
        (DECISION_ID, TRACE_ID, TIMESTAMP),
    )


def _insert_row(
    connection: sqlite3.Connection, table: str, values: dict[str, object]
) -> None:
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    connection.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values())
    )


def _valid_row(table: str) -> dict[str, object]:
    rows = {
        "traces": {
            "trace_id": TRACE_ID,
            "agent_name": "agent",
            "agent_version": "version",
            "started_at": TIMESTAMP,
            "status": "ok",
            "environment": "dev",
        },
        "spans": {
            "span_id": SPAN_ID,
            "trace_id": TRACE_ID,
            "name": "retrieve",
            "span_kind": "retrieval",
            "started_at": TIMESTAMP,
            "attributes": "{}",
        },
        "decisions": {
            "decision_id": DECISION_ID,
            "trace_id": TRACE_ID,
            "agent_name": "agent",
            "agent_version": "version",
            "entity_type": "sku_dc",
            "entity_id": "sku-1",
            "decision_type": "flag_exception",
            "recommendation": "{}",
            "rationale": "reason",
            "rationale_citations": "[]",
            "confidence": 0.5,
            "alternatives_considered": "[]",
            "decided_at": TIMESTAMP,
        },
        "evidence": {
            "decision_id": DECISION_ID,
            "evidence_id": "inventory_position",
            "source_system": "BY",
            "source_ref": "item/1",
            "field_name": "on_hand",
            "field_value_json": "0",
            "weight": 0.8,
            "retrieved_at": TIMESTAMP,
        },
        "overrides": {
            "override_id": OVERRIDE_ID,
            "decision_id": DECISION_ID,
            "actor": "hashed-actor",
            "action": "accepted",
            "created_at": TIMESTAMP,
            "idempotency_key": "request-1",
        },
        "outcomes": {
            "outcome_id": OUTCOME_ID,
            "decision_id": DECISION_ID,
            "outcome_type": "stockout_occurred",
            "observed_at": TIMESTAMP,
            "horizon_days": 14,
            "value": '{"occurred":true}',
        },
        "eval_runs": {
            "eval_run_id": EVAL_RUN_ID,
            "suite_id": "supply-exceptions",
            "suite_version": "v1",
            "agent_version": "version",
            "run_at": TIMESTAMP,
            "run_kind": "deterministic",
        },
        "eval_results": {
            "eval_result_id": EVAL_RESULT_ID,
            "eval_run_id": EVAL_RUN_ID,
            "case_id": "case-1",
            "assertion_name": "is-valid",
            "passed": 1,
            "run_at": TIMESTAMP,
        },
        "feedback": {
            "feedback_id": FEEDBACK_ID,
            "decision_id": DECISION_ID,
            "verdict": "agree",
            "created_at": TIMESTAMP,
            "idempotency_key": "request-1",
        },
    }
    return dict(rows[table])


def _insert_required_parents(connection: sqlite3.Connection, table: str) -> None:
    if table in {"spans", "decisions", "evidence", "overrides", "outcomes", "feedback"}:
        _insert_trace(connection)
    if table in {"evidence", "overrides", "outcomes", "feedback"}:
        _insert_row(connection, "decisions", _valid_row("decisions"))
    if table == "eval_results":
        _insert_row(connection, "eval_runs", _valid_row("eval_runs"))


def _legacy_timestamp_check(column: str) -> str:
    return (
        f"{column} GLOB '????-??-??T??:??:??*Z' AND "
        f"strftime('%Y-%m-%dT%H:%M:%fZ', {column}) IS NOT NULL"
    )


_LEGACY_TIMESTAMP_CHECKS = {
    "started_at": _legacy_timestamp_check("started_at"),
    "ended_at": f"ended_at IS NULL OR ({_legacy_timestamp_check('ended_at')})",
    "decided_at": _legacy_timestamp_check("decided_at"),
    "retrieved_at": _legacy_timestamp_check("retrieved_at"),
    "created_at": _legacy_timestamp_check("created_at"),
    "observed_at": _legacy_timestamp_check("observed_at"),
    "run_at": _legacy_timestamp_check("run_at"),
}


def _legacy_schema_sql() -> str:
    """Return the pre-strict version of the released initial schema."""
    strict_schema = (STORE_ROOT / "migrations" / "001_initial.sql").read_text(
        encoding="utf-8"
    )
    legacy_lines: list[str] = []
    for line in strict_schema.splitlines():
        for column, check in _LEGACY_TIMESTAMP_CHECKS.items():
            prefix = f"    {column} TEXT"
            if line.startswith(prefix):
                suffix = "," if line.endswith(",") else ""
                line = f"{line[:line.index(' CHECK ')]} CHECK ({check}){suffix}"
                break
        legacy_lines.append(line)
    return "\n".join(legacy_lines)


def _create_pre_strict_database(
    path: Path, schema_sql: str | None = None
) -> sqlite3.Connection:
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(schema_sql or _legacy_schema_sql())
    return connection


def _seed_all_legacy_records(connection: sqlite3.Connection) -> None:
    _insert_trace(connection)
    _insert_row(connection, "spans", _valid_row("spans"))
    child_span = _valid_row("spans")
    child_span["span_id"] = CHILD_SPAN_ID
    child_span["parent_span_id"] = SPAN_ID
    _insert_row(connection, "spans", child_span)
    _insert_row(connection, "decisions", _valid_row("decisions"))
    _insert_row(connection, "evidence", _valid_row("evidence"))
    _insert_row(connection, "overrides", _valid_row("overrides"))
    _insert_row(connection, "outcomes", _valid_row("outcomes"))
    legacy_eval_run = _valid_row("eval_runs")
    del legacy_eval_run["run_kind"]  # the pre-strict/001 schema predates run_kind
    _insert_row(connection, "eval_runs", legacy_eval_run)
    _insert_row(connection, "eval_results", _valid_row("eval_results"))


def test_open_reports_invalid_timestamps_in_a_pre_strict_database(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    legacy = _create_pre_strict_database(path)
    invalid_trace = _valid_row("traces")
    invalid_trace["started_at"] = INVALID_TIMESTAMP
    _insert_row(legacy, "traces", invalid_trace)
    legacy.commit()
    legacy.close()

    with pytest.raises(RuntimeError, match="strict UTC RFC3339"):
        Database.open(path)

    unchanged = sqlite3.connect(path)
    try:
        assert unchanged.execute("SELECT started_at FROM traces").fetchone()[0] == INVALID_TIMESTAMP
        schema = unchanged.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'traces'"
        ).fetchone()[0]
        assert "strftime('%Y-%m-%dT%H:%M:%fZ'" in schema
    finally:
        unchanged.close()


def test_open_refuses_an_incomplete_pre_strict_schema(tmp_path: Path) -> None:
    path = tmp_path / "partial-legacy.sqlite3"
    legacy = _create_pre_strict_database(path)
    legacy.execute("DROP TABLE eval_results")
    legacy.executescript((STORE_ROOT / "migrations" / "001_initial.sql").read_text())
    legacy.commit()
    legacy.close()

    with pytest.raises(TimestampMigrationError, match="unsupported schema"):
        Database.open(path)


def test_open_refuses_a_view_named_as_a_glassbox_table(tmp_path: Path) -> None:
    path = tmp_path / "view-collision.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("CREATE VIEW traces AS SELECT 'preserve me' AS note")
    view_sql = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = 'traces'"
    ).fetchone()[0]
    connection.commit()
    connection.close()

    with pytest.raises(TimestampMigrationError, match="unsupported schema"):
        Database.open(path)

    unchanged = sqlite3.connect(path)
    try:
        assert unchanged.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'view' AND name = 'traces'"
        ).fetchone()[0] == view_sql
    finally:
        unchanged.close()


def test_open_refuses_an_index_named_as_a_glassbox_table(tmp_path: Path) -> None:
    """An index (or trigger) can share SQLite's single schema-object namespace
    with a reserved table name without being attached to that table, so a
    collision check keyed only on tbl_name misses it -- and CREATE TABLE then
    fails with a raw, uncaught OperationalError instead of a clean error."""
    path = tmp_path / "index-collision.sqlite3"
    connection = sqlite3.connect(path)
    connection.execute("CREATE TABLE unrelated (col TEXT)")
    connection.execute("CREATE INDEX traces ON unrelated(col)")
    connection.commit()
    connection.close()

    with pytest.raises(TimestampMigrationError, match="unsupported schema"):
        Database.open(path)

    unchanged = sqlite3.connect(path)
    try:
        assert (
            unchanged.execute(
                "SELECT type FROM sqlite_master WHERE name = 'traces'"
            ).fetchone()[0]
            == "index"
        )
    finally:
        unchanged.close()


def test_open_refuses_legacy_schema_with_replaced_timestamp_checks(tmp_path: Path) -> None:
    path = tmp_path / "modified-timestamp-legacy.sqlite3"
    schema_sql = _legacy_schema_sql()
    for column in _LEGACY_TIMESTAMP_CHECKS:
        schema_sql = schema_sql.replace(
            f"strftime('%Y-%m-%dT%H:%M:%fZ', {column})",
            f"datetime({column})",
        )
    modified = _create_pre_strict_database(path, schema_sql)
    _insert_row(modified, "traces", _valid_row("traces"))
    expected_schema = dict(
        modified.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type IN ('table', 'index') AND sql IS NOT NULL ORDER BY name"
        ).fetchall()
    )
    modified.commit()
    modified.close()

    with pytest.raises(TimestampMigrationError, match="unsupported schema"):
        Database.open(path)

    unchanged = sqlite3.connect(path)
    try:
        assert unchanged.execute("SELECT trace_id FROM traces").fetchone()[0] == TRACE_ID
        assert dict(
            unchanged.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type IN ('table', 'index') AND sql IS NOT NULL ORDER BY name"
            ).fetchall()
        ) == expected_schema
    finally:
        unchanged.close()


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        (
            "status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'partial'))",
            "status TEXT NOT NULL CHECK (status IN ('ok', 'partial'))",
        ),
        (
            "attributes TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attributes))\n);",
            "attributes TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(attributes)),\n"
            "    legacy_note TEXT\n);",
        ),
        (
            "CREATE INDEX IF NOT EXISTS idx_decisions_type_confidence "
            "ON decisions(decision_type, confidence);",
            "CREATE INDEX IF NOT EXISTS idx_decisions_type_confidence "
            "ON decisions(decision_type, confidence);\n"
            "CREATE INDEX idx_traces_agent_name ON traces(agent_name);",
        ),
    ],
)
def test_open_refuses_a_modified_complete_pre_strict_schema(
    tmp_path: Path, original: str, replacement: str
) -> None:
    path = tmp_path / "modified-legacy.sqlite3"
    schema_sql = _legacy_schema_sql().replace(original, replacement, 1)
    modified = _create_pre_strict_database(path, schema_sql)
    _insert_row(modified, "traces", _valid_row("traces"))
    expected_schema = dict(
        modified.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type IN ('table', 'index') AND sql IS NOT NULL ORDER BY name"
        ).fetchall()
    )
    modified.commit()
    modified.close()

    with pytest.raises(TimestampMigrationError, match="unsupported schema"):
        Database.open(path)

    unchanged = sqlite3.connect(path)
    try:
        assert unchanged.execute("SELECT trace_id FROM traces").fetchone()[0] == TRACE_ID
        assert dict(
            unchanged.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type IN ('table', 'index') AND sql IS NOT NULL ORDER BY name"
            ).fetchall()
        ) == expected_schema
    finally:
        unchanged.close()


def test_open_rebuilds_pre_strict_database_without_losing_records(tmp_path: Path) -> None:
    path = tmp_path / "legacy.sqlite3"
    legacy = _create_pre_strict_database(path)
    _seed_all_legacy_records(legacy)
    legacy.commit()
    legacy.close()

    migrated = Database.open(path)
    connection = migrated.connection

    for table, count in {
        "traces": 1,
        "spans": 2,
        "decisions": 1,
        "evidence": 1,
        "overrides": 1,
        "outcomes": 1,
        "eval_runs": 1,
        "eval_results": 1,
    }.items():
        assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == count
    parent_span_id = connection.execute(
        "SELECT parent_span_id FROM spans WHERE span_id = ?", (CHILD_SPAN_ID,)
    ).fetchone()[0]
    assert parent_span_id == SPAN_ID
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    invalid_trace = _valid_row("traces")
    invalid_trace["trace_id"] = "01ARZ3NDEKTSV4RRFFQ69G5FC0"
    invalid_trace["started_at"] = INVALID_TIMESTAMP
    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(connection, "traces", invalid_trace)
    migrated.close()

    reopened = Database.open(path)
    try:
        assert reopened.connection.execute("SELECT COUNT(*) FROM spans").fetchone()[0] == 2
        assert reopened.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert reopened.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5_000
    finally:
        reopened.close()


def test_open_creates_every_p0_table_and_required_indexes(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "glassbox.sqlite3")
    connection = database.connection

    tables = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    expected_tables = {
        "traces",
        "spans",
        "decisions",
        "evidence",
        "overrides",
        "outcomes",
        "eval_runs",
        "eval_results",
    }
    assert expected_tables <= tables

    indexes = {
        row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
    }
    assert {
        "idx_decisions_agent_decided_at",
        "idx_decisions_entity",
        "idx_decisions_type_confidence",
    } <= indexes


def test_schema_sql_matches_the_released_migrations() -> None:
    """schema.sql is documentation, not what Database.open() runs (see
    glassbox/store/database.py) — nothing regenerates it, so a later migration
    that isn't mirrored here would drift silently. Fail loudly instead."""
    schema_sql = (STORE_ROOT / "schema.sql").read_text(encoding="utf-8")
    initial_migration = (STORE_ROOT / "migrations" / "001_initial.sql").read_text(encoding="utf-8")
    feedback_migration = (STORE_ROOT / "migrations" / "002_feedback.sql").read_text(
        encoding="utf-8"
    )
    judge_calibration_migration = (
        STORE_ROOT / "migrations" / "003_judge_calibration.sql"
    ).read_text(encoding="utf-8")
    drift_migration = (STORE_ROOT / "migrations" / "004_drift_monitoring.sql").read_text(
        encoding="utf-8"
    )
    outcome_migration = (STORE_ROOT / "migrations" / "005_outcome_reconciliation.sql").read_text(
        encoding="utf-8"
    )
    remediation_migration = (STORE_ROOT / "migrations" / "006_p3_p4_remediation.sql").read_text(
        encoding="utf-8"
    )
    counterfactual_migration = (
        STORE_ROOT / "migrations" / "007_counterfactual_prompts.sql"
    ).read_text(encoding="utf-8")
    counterfactual_status_migration = (
        STORE_ROOT / "migrations" / "008_counterfactual_outcome_status.sql"
    ).read_text(encoding="utf-8")
    counterfactual_execution_migration = (
        STORE_ROOT / "migrations" / "009_counterfactual_execution_mode.sql"
    ).read_text(encoding="utf-8")
    discord_migration = (STORE_ROOT / "migrations" / "010_discord_deliveries.sql").read_text(
        encoding="utf-8"
    )
    day_end_migration = (STORE_ROOT / "migrations" / "011_day_end_timestamps.sql").read_text(
        encoding="utf-8"
    )
    assert schema_sql == (
        f"{initial_migration}\n{feedback_migration}\n{judge_calibration_migration}\n{drift_migration}"
        f"\n{outcome_migration}\n{remediation_migration}\n{counterfactual_migration}"
        f"\n{counterfactual_status_migration}"
        f"\n{counterfactual_execution_migration}"
        f"\n{discord_migration}"
        f"\n{day_end_migration}"
    )


@pytest.mark.parametrize(
    "provenance",
    [
        {"source_id": "source"},
        {"reconciliation_policy_version": "v1"},
        {"reconciliation_policy_hash": "a" * 64},
        {"source_id": "source", "reconciliation_policy_version": "v1"},
        {"source_id": "source", "reconciliation_policy_hash": "a" * 64},
        {"source_id": "source", "reconciliation_policy_version": "v1",
         "reconciliation_policy_hash": "short"},
    ],
)
def test_outcome_schema_requires_paired_provenance(
    tmp_path: Path, provenance: dict[str, str]
) -> None:
    database = Database.open(tmp_path / "outcomes.sqlite3")
    _insert_decision(database.connection)
    values = _valid_row("outcomes") | provenance
    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(database.connection, "outcomes", values)
    database.close()


def test_outcome_source_ids_are_unique_but_legacy_nulls_are_allowed(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "outcomes.sqlite3")
    _insert_decision(database.connection)
    values = _valid_row("outcomes")
    _insert_row(database.connection, "outcomes", values)
    values["outcome_id"] = "01ARZ3NDEKTSV4RRFFQ69G5FC0"
    _insert_row(database.connection, "outcomes", values)
    values.update(source_id="source", reconciliation_policy_version="v1",
                  reconciliation_policy_hash="a" * 64)
    values["outcome_id"] = "01ARZ3NDEKTSV4RRFFQ69G5FC1"
    _insert_row(database.connection, "outcomes", values)
    values["outcome_id"] = "01ARZ3NDEKTSV4RRFFQ69G5FC2"
    with pytest.raises(sqlite3.IntegrityError, match="source_id"):
        _insert_row(database.connection, "outcomes", values)
    database.close()


def _seed_drift(database: Database) -> tuple[str, str]:
    start = datetime(2026, 9, 1, tzinfo=UTC)
    baseline_id = "01ARZ3NDEKTSV4RRFFQ69G5FD0"
    run_id = "01ARZ3NDEKTSV4RRFFQ69G5FD1"
    names = ("confidence", "decision_type", "trace_latency_ms", "trace_cost_usd")
    repository = Repository(database)
    repository.record_drift_baseline(
        DriftBaselineInsert(
            baseline_id,
            "agent",
            "v1",
            "a" * 64,
            start,
            start + timedelta(days=1),
            start + timedelta(days=2),
            {},
            {name: {} for name in names},
        )
    )
    repository.record_drift_run(
        DriftRunInsert(
            run_id,
            baseline_id,
            "agent",
            "v1",
            "a" * 64,
            start + timedelta(days=2),
            start + timedelta(days=1),
            start + timedelta(days=2),
            "healthy",
            None,
            {},
            {},
        ),
        tuple(
            DriftResultInsert(
                f"01ARZ3NDEKTSV4RRFFQ69G5FD{index + 2}",
                name,
                "decision" if index < 2 else "trace",
                "psi" if index < 2 else "cusum",
                "healthy",
                1,
                1,
                0.0,
                0.1,
                0.2,
                {},
            )
            for index, name in enumerate(names)
        ),
    )
    return baseline_id, run_id


@pytest.mark.parametrize("table", ["drift_runs", "drift_results"])
@pytest.mark.parametrize(
    "status,reason",
    [
        ("insufficient_data", None),
        ("insufficient_data", ""),
        ("insufficient_data", "   "),
        ("healthy", "unexpected"),
        ("watch", "unexpected"),
        ("drift_detected", "unexpected"),
    ],
)
def test_drift_schema_rejects_incoherent_status_reason(
    tmp_path: Path,
    table: str,
    status: str,
    reason: str | None,
) -> None:
    database = Database.open(tmp_path / "drift-reason.sqlite3")
    _seed_drift(database)
    with pytest.raises(sqlite3.IntegrityError):
        database.connection.execute(
            f"UPDATE {table} SET status = ?, status_reason = ?",
            (status, reason),
        )
    database.close()


def test_drift_schema_rejects_branching_baseline_supersession(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "drift-branch.sqlite3")
    baseline_id, _ = _seed_drift(database)
    query = (
        "INSERT INTO drift_baselines SELECT ?, agent_name, policy_version, policy_hash, "
        "baseline_start, baseline_end, created_at, version_counts_json, reference_json, ? "
        "FROM drift_baselines WHERE baseline_id = ?"
    )
    database.connection.execute(query, ("01ARZ3NDEKTSV4RRFFQ69G5FDA", baseline_id, baseline_id))
    with pytest.raises(sqlite3.IntegrityError):
        database.connection.execute(query, ("01ARZ3NDEKTSV4RRFFQ69G5FDB", baseline_id, baseline_id))
    database.close()


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-08-22 14:30:45Z",
        "2026-08-22T14:30:45 Z",
        "2026-02-30T14:30:45Z",
        "2026-08-22T24:00:00Z",
        "2026-08-22T14:30:45.1Z",
        "2026-08-22T14:30:45.000Z",
        "2026-08-22T14:30:45.1234Z",
        "2026-08-22T14:30:45.123000Z",
    ],
)
def test_schema_rejects_noncanonical_or_invalid_utc_timestamps(
    tmp_path: Path, timestamp: str
) -> None:
    connection = Database.open(tmp_path / "glassbox.sqlite3").connection
    values = _valid_row("traces")
    values["started_at"] = timestamp

    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(connection, "traces", values)


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-08-22T14:30:45Z",
        "2026-08-22T14:30:45.123Z",
        "2026-08-22T14:30:45.123456Z",
    ],
)
def test_schema_accepts_canonical_utc_timestamps(tmp_path: Path, timestamp: str) -> None:
    connection = Database.open(tmp_path / "glassbox.sqlite3").connection
    values = _valid_row("traces")
    values["started_at"] = timestamp

    _insert_row(connection, "traces", values)


@pytest.mark.parametrize(
    ("table", "column", "invalid_value"),
    [
        ("traces", "trace_id", "not-a-ulid"),
        ("traces", "started_at", INVALID_TIMESTAMP),
        ("traces", "ended_at", INVALID_TIMESTAMP),
        ("traces", "status", "unknown"),
        ("traces", "environment", "test"),
        ("traces", "total_tokens", -1),
        ("traces", "total_cost_usd", -0.01),
        ("traces", "latency_ms", -0.01),
        ("traces", "attributes", "not-json"),
        ("spans", "span_id", "not-a-ulid"),
        ("spans", "span_kind", "unknown"),
        ("spans", "started_at", INVALID_TIMESTAMP),
        ("spans", "ended_at", INVALID_TIMESTAMP),
        ("spans", "attributes", "not-json"),
        ("spans", "tokens_in", -1),
        ("spans", "tokens_out", -1),
        ("spans", "latency_ms", -0.01),
        ("decisions", "decision_id", "not-a-ulid"),
        ("decisions", "recommendation", "not-json"),
        ("decisions", "rationale_citations", "not-json"),
        ("decisions", "confidence", -0.01),
        ("decisions", "confidence", 1.01),
        ("decisions", "alternatives_considered", "not-json"),
        ("decisions", "decided_at", INVALID_TIMESTAMP),
        ("evidence", "field_value_json", "not-json"),
        ("evidence", "retrieved_at", INVALID_TIMESTAMP),
        ("overrides", "override_id", "not-a-ulid"),
        ("overrides", "action", "unknown"),
        ("overrides", "modified_value", "not-json"),
        ("overrides", "created_at", INVALID_TIMESTAMP),
        ("outcomes", "outcome_id", "not-a-ulid"),
        ("outcomes", "observed_at", INVALID_TIMESTAMP),
        ("outcomes", "horizon_days", -1),
        ("outcomes", "value", "not-json"),
        ("outcomes", "label", "unknown"),
        ("eval_runs", "eval_run_id", "not-a-ulid"),
        ("eval_runs", "run_at", INVALID_TIMESTAMP),
        ("eval_runs", "run_kind", "unknown"),
        ("eval_results", "eval_result_id", "not-a-ulid"),
        ("eval_results", "passed", 2),
        ("eval_results", "run_at", INVALID_TIMESTAMP),
        ("eval_results", "self_judge_bypassed", 2),
        ("feedback", "feedback_id", "not-a-ulid"),
        ("feedback", "verdict", "unknown"),
    ],
)
def test_schema_rejects_every_declared_check_constraint(
    tmp_path: Path, table: str, column: str, invalid_value: object
) -> None:
    connection = Database.open(tmp_path / "glassbox.sqlite3").connection
    _insert_required_parents(connection, table)
    values = _valid_row(table)
    values[column] = invalid_value

    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(connection, table, values)


def test_open_is_idempotent_and_configures_sqlite_per_connection(tmp_path: Path) -> None:
    path = tmp_path / "glassbox.sqlite3"
    first = Database.open(path, busy_timeout_ms=1_234)
    second = Database.open(path, busy_timeout_ms=1_234)

    for database in (first, second):
        assert database.connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert database.connection.execute("PRAGMA busy_timeout").fetchone()[0] == 1_234
        assert database.connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_schema_enforces_status_confidence_and_utc_timestamp_constraints(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "glassbox.sqlite3")
    connection = database.connection

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO traces (
                trace_id, agent_name, agent_version, started_at, status, environment
            )
            VALUES (?, 'agent', 'version', ?, 'unknown', 'dev')
            """,
            (TRACE_ID, TIMESTAMP),
        )

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO traces (
                trace_id, agent_name, agent_version, started_at, status, environment
            )
            VALUES (?, 'agent', 'version', '2026-08-22T14:30:45+00:00', 'ok', 'dev')
            """,
            (TRACE_ID,),
        )

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO traces (
                trace_id, agent_name, agent_version, started_at, status, environment
            )
            VALUES (?, 'agent', 'version', '2026-99-99T99:99:99Z', 'ok', 'dev')
            """,
            (TRACE_ID,),
        )

    _insert_trace(connection)
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO decisions (
                decision_id, trace_id, agent_name, agent_version, entity_type, entity_id,
                decision_type, recommendation, rationale, rationale_citations, confidence,
                alternatives_considered, decided_at
            ) VALUES (?, ?, 'agent', 'version', 'sku_dc', 'sku-1', 'flag_exception',
                      '{}', 'reason', '[]', 1.01, '[]', ?)
            """,
            (DECISION_ID, TRACE_ID, TIMESTAMP),
        )


def test_schema_rejects_non_ulid_system_identifiers(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "glassbox.sqlite3")

    with pytest.raises(sqlite3.IntegrityError):
        database.connection.execute(
            """
            INSERT INTO traces (
                trace_id, agent_name, agent_version, started_at, status, environment
            )
            VALUES ('not-a-ulid', 'agent', 'version', ?, 'ok', 'dev')
            """,
            (TIMESTAMP,),
        )


def test_schema_defines_foreign_keys_and_decision_scoped_evidence_keys(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "glassbox.sqlite3")
    connection = database.connection

    expected_foreign_keys = {
        "spans": {"traces", "spans"},
        "decisions": {"traces"},
        "evidence": {"decisions"},
        "overrides": {"decisions", "overrides"},
        "outcomes": {"decisions"},
        "eval_results": {"eval_runs", "decisions"},
    }
    for table, parents in expected_foreign_keys.items():
        foreign_keys = {row[2] for row in connection.execute(f"PRAGMA foreign_key_list({table})")}
        assert foreign_keys == parents

    _insert_decision(connection)
    connection.execute(
        """
        INSERT INTO evidence (
            decision_id, evidence_id, source_system, source_ref, field_name,
            field_value_json, weight, retrieved_at
        ) VALUES (?, 'inventory_position', 'BY', 'item/1', 'on_hand', '0', 0.8, ?)
        """,
        (DECISION_ID, TIMESTAMP),
    )
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO evidence (
                decision_id, evidence_id, source_system, source_ref, field_name,
                field_value_json, weight, retrieved_at
            ) VALUES (?, 'inventory_position', 'BY', 'item/1', 'on_hand', '1', 0.8, ?)
            """,
            (DECISION_ID, TIMESTAMP),
        )


def test_unlabelled_trace_deletion_cascades_to_spans_decisions_and_evidence(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "glassbox.sqlite3")
    connection = database.connection
    _insert_decision(connection)
    connection.execute(
        """
        INSERT INTO spans (span_id, trace_id, name, span_kind, started_at, attributes)
        VALUES (?, ?, 'retrieve', 'retrieval', ?, '{}')
        """,
        (SPAN_ID, TRACE_ID, TIMESTAMP),
    )
    connection.execute(
        """
        INSERT INTO evidence (
            decision_id, evidence_id, source_system, source_ref, field_name,
            field_value_json, weight, retrieved_at
        ) VALUES (?, 'inventory_position', 'BY', 'item/1', 'on_hand', '0', 0.8, ?)
        """,
        (DECISION_ID, TIMESTAMP),
    )

    connection.execute("DELETE FROM traces WHERE trace_id = ?", (TRACE_ID,))

    for table in ("traces", "spans", "decisions", "evidence"):
        assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_parent_span_deletion_cascades_to_child_spans(tmp_path: Path) -> None:
    connection = Database.open(tmp_path / "glassbox.sqlite3").connection
    _insert_trace(connection)
    _insert_row(connection, "spans", _valid_row("spans"))
    child = _valid_row("spans")
    child["span_id"] = CHILD_SPAN_ID
    child["parent_span_id"] = SPAN_ID
    _insert_row(connection, "spans", child)

    connection.execute("DELETE FROM spans WHERE span_id = ?", (SPAN_ID,))

    assert connection.execute("SELECT COUNT(*) FROM spans").fetchone()[0] == 0


def test_eval_run_deletion_cascades_to_eval_results(tmp_path: Path) -> None:
    connection = Database.open(tmp_path / "glassbox.sqlite3").connection
    _insert_row(connection, "eval_runs", _valid_row("eval_runs"))
    _insert_row(connection, "eval_results", _valid_row("eval_results"))

    connection.execute("DELETE FROM eval_runs WHERE eval_run_id = ?", (EVAL_RUN_ID,))

    assert connection.execute("SELECT COUNT(*) FROM eval_results").fetchone()[0] == 0


@pytest.mark.parametrize("label_table", ["overrides", "outcomes"])
def test_overrides_and_outcomes_restrict_trace_deletion(tmp_path: Path, label_table: str) -> None:
    database = Database.open(tmp_path / "glassbox.sqlite3")
    connection = database.connection
    _insert_decision(connection)

    if label_table == "overrides":
        connection.execute(
            """
            INSERT INTO overrides (
                override_id, decision_id, actor, action, created_at, idempotency_key
            ) VALUES (?, ?, 'hashed-actor', 'accepted', ?, 'request-1')
            """,
            (OVERRIDE_ID, DECISION_ID, TIMESTAMP),
        )
    else:
        connection.execute(
            """
            INSERT INTO outcomes (
                outcome_id, decision_id, outcome_type, observed_at, horizon_days, value
            )
            VALUES (?, ?, 'stockout_occurred', ?, 14, '{"occurred":true}')
            """,
            (OUTCOME_ID, DECISION_ID, TIMESTAMP),
        )

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("DELETE FROM traces WHERE trace_id = ?", (TRACE_ID,))


@pytest.mark.parametrize("child_table", ["overrides", "outcomes"])
def test_overrides_and_outcomes_restrict_direct_decision_deletion(
    tmp_path: Path, child_table: str
) -> None:
    connection = Database.open(tmp_path / "glassbox.sqlite3").connection
    _insert_decision(connection)
    _insert_row(connection, child_table, _valid_row(child_table))

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("DELETE FROM decisions WHERE decision_id = ?", (DECISION_ID,))


def test_superseded_override_restricts_deletion_of_its_predecessor(tmp_path: Path) -> None:
    connection = Database.open(tmp_path / "glassbox.sqlite3").connection
    _insert_decision(connection)
    _insert_row(connection, "overrides", _valid_row("overrides"))
    superseding = _valid_row("overrides")
    superseding["override_id"] = SUPERSEDING_OVERRIDE_ID
    superseding["supersedes_override_id"] = OVERRIDE_ID
    superseding["idempotency_key"] = "request-2"
    _insert_row(connection, "overrides", superseding)

    with pytest.raises(sqlite3.IntegrityError):
        connection.execute("DELETE FROM overrides WHERE override_id = ?", (OVERRIDE_ID,))


@pytest.mark.parametrize(
    ("reasoning_quality_score", "reasoning_quality_rubric_version", "should_succeed"),
    [
        (None, None, True),
        (3, "reasoning_quality_v1", True),
        (0, "reasoning_quality_v1", False),
        (6, "reasoning_quality_v1", False),
        (3, None, False),
        (None, "reasoning_quality_v1", False),
    ],
)
def test_feedback_score_and_rubric_version_are_paired(
    tmp_path: Path,
    reasoning_quality_score: int | None,
    reasoning_quality_rubric_version: str | None,
    should_succeed: bool,
) -> None:
    connection = Database.open(tmp_path / "glassbox.sqlite3").connection
    _insert_required_parents(connection, "feedback")
    values = _valid_row("feedback")
    values["reasoning_quality_score"] = reasoning_quality_score
    values["reasoning_quality_rubric_version"] = reasoning_quality_rubric_version

    if should_succeed:
        _insert_row(connection, "feedback", values)
        row = connection.execute(
            "SELECT reasoning_quality_score, reasoning_quality_rubric_version "
            "FROM feedback WHERE feedback_id = ?",
            (values["feedback_id"],),
        ).fetchone()
        assert tuple(row) == (reasoning_quality_score, reasoning_quality_rubric_version)
    else:
        with pytest.raises(sqlite3.IntegrityError):
            _insert_row(connection, "feedback", values)


def _complete_judge_eval_run(eval_run_id: str) -> dict[str, object]:
    row = _valid_row("eval_runs")
    row["eval_run_id"] = eval_run_id
    row.update(
        run_kind="judge",
        judge_provider="anthropic",
        judge_model="claude-sonnet-5",
        rubric_version="reasoning_quality_v1",
        judge_temperature=0,
        self_judge_allowed=0,
        status="passed",
        status_reason="all rubric checks passed",
        judge_failure_count=0,
    )
    return row


def test_judge_run_requires_complete_provenance_and_decision_result(tmp_path: Path) -> None:
    connection = Database.open(tmp_path / "glassbox.sqlite3").connection
    _insert_decision(connection)

    deterministic_run = _valid_row("eval_runs")
    _insert_row(connection, "eval_runs", deterministic_run)

    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(
            connection,
            "eval_runs",
            _valid_row("eval_runs")
            | {"eval_run_id": JUDGE_EVAL_RUN_ID_A, "judge_provider": "anthropic"},
        )

    complete_judge_run = _complete_judge_eval_run(JUDGE_EVAL_RUN_ID_B)
    _insert_row(connection, "eval_runs", complete_judge_run)

    for field, value in (
        ("judge_provider", None),
        ("judge_model", None),
        ("rubric_version", None),
        ("judge_temperature", None),
        ("judge_temperature", 0.2),
        ("self_judge_allowed", None),
        ("self_judge_allowed", 2),
        ("status", None),
        ("status", "unknown"),
        ("status_reason", None),
        ("judge_failure_count", None),
        ("judge_failure_count", -1),
    ):
        incomplete_judge_run = dict(complete_judge_run) | {
            "eval_run_id": JUDGE_EVAL_RUN_ID_C,
            field: value,
        }
        with pytest.raises(sqlite3.IntegrityError):
            _insert_row(connection, "eval_runs", incomplete_judge_run)

    deterministic_result = _valid_row("eval_results") | {
        "eval_run_id": deterministic_run["eval_run_id"]
    }
    _insert_row(connection, "eval_results", deterministic_result)
    assert tuple(
        connection.execute(
            "SELECT decision_id, self_judge_bypassed FROM eval_results WHERE eval_result_id = ?",
            (deterministic_result["eval_result_id"],),
        ).fetchone()
    ) == (None, 0)

    judge_result = _valid_row("eval_results") | {
        "eval_result_id": JUDGE_EVAL_RESULT_ID,
        "eval_run_id": complete_judge_run["eval_run_id"],
        "decision_id": DECISION_ID,
        "self_judge_bypassed": 1,
    }
    _insert_row(connection, "eval_results", judge_result)
    assert tuple(
        connection.execute(
            "SELECT decision_id, self_judge_bypassed FROM eval_results WHERE eval_result_id = ?",
            (JUDGE_EVAL_RESULT_ID,),
        ).fetchone()
    ) == (DECISION_ID, 1)

    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(
            connection,
            "eval_results",
            _valid_row("eval_results")
            | {
                "eval_result_id": JUDGE_EVAL_RESULT_ID_INVALID,
                "eval_run_id": complete_judge_run["eval_run_id"],
                "self_judge_bypassed": 2,
            },
        )

    with pytest.raises(sqlite3.IntegrityError):
        _insert_row(
            connection,
            "eval_results",
            _valid_row("eval_results")
            | {
                "eval_result_id": JUDGE_EVAL_RESULT_ID_MISSING_DECISION,
                "eval_run_id": complete_judge_run["eval_run_id"],
                "decision_id": MISSING_DECISION_ID,
            },
        )
