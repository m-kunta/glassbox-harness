"""SQLite connection and schema initialization for the local event store."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from threading import RLock

_BASE_TABLES = (
    "traces",
    "spans",
    "decisions",
    "evidence",
    "overrides",
    "outcomes",
    "eval_runs",
    "eval_results",
)
_BASE_INDEXES = (
    "idx_decisions_agent_decided_at",
    "idx_decisions_entity",
    "idx_decisions_type_confidence",
)
_DRIFT_TABLES = ("drift_baselines", "drift_runs", "drift_results")
_DRIFT_INDEXES = ("idx_drift_baselines_agent_policy", "idx_drift_runs_agent_created")
_OUTCOME_INDEXES = ("idx_outcomes_source_id",)
_REMEDIATION_INDEXES = ("idx_outcomes_source_policy", "idx_drift_baselines_superseded")
_COUNTERFACTUAL_TABLES = ("counterfactual_runs", "counterfactual_results")
_COUNTERFACTUAL_INDEXES = ("idx_counterfactual_runs_created", "idx_counterfactual_results_decision")
_COUNTERFACTUAL_TRIGGERS = (
    "counterfactual_runs_no_update",
    "counterfactual_runs_no_delete",
    "counterfactual_results_no_update",
    "counterfactual_results_no_delete",
    "counterfactual_runs_no_replace",
    "counterfactual_results_no_replace",
)
_DISCORD_TABLES = ("discord_deliveries",)
_DISCORD_INDEXES = ("idx_discord_deliveries_delivered", "idx_discord_deliveries_pending")
_DISCORD_TRIGGERS = (
    "discord_deliveries_no_delete",
    "discord_deliveries_finalize_only",
    "discord_deliveries_no_replace",
)
_TABLES = _BASE_TABLES + ("feedback",) + _DRIFT_TABLES + _COUNTERFACTUAL_TABLES + _DISCORD_TABLES
_INDEXES = (
    _BASE_INDEXES
    + _DRIFT_INDEXES
    + _OUTCOME_INDEXES
    + _REMEDIATION_INDEXES
    + _COUNTERFACTUAL_INDEXES
    + _DISCORD_INDEXES
)
_BASE_SCHEMA_OBJECTS = _BASE_TABLES + _BASE_INDEXES
_SCHEMA_OBJECTS = _TABLES + _INDEXES + _COUNTERFACTUAL_TRIGGERS + _DISCORD_TRIGGERS
_LEGACY_TABLE_PREFIX = "__glassbox_pre_strict_"
_JUDGE_CALIBRATION_TABLES = ("feedback", "eval_runs", "eval_results")
_JUDGE_CALIBRATION_TABLE_PREFIX = "__glassbox_pre_judge_calibration_"
_TIMESTAMP_TABLES = (
    _BASE_TABLES
    + ("drift_baselines", "drift_runs")
    + _COUNTERFACTUAL_TABLES
    + _DISCORD_TABLES
)
_TIMESTAMP_TABLE_PREFIX = "__glassbox_pre_day_end_"
_UTC_OFFSET = timedelta(0)


class TimestampMigrationError(RuntimeError):
    """A pre-strict database cannot be upgraded without changing stored data."""


class ReadOnlyDatabaseError(RuntimeError):
    """A database cannot safely serve Glassbox's strict read-only contract."""


def _timestamp_sort_key(value: str) -> int:
    """Return a stable integer ordering key for one stored UTC RFC3339 timestamp.

    Stored timestamps mix second/millisecond/microsecond precision (all valid
    per the schema's CHECK constraints), so comparing the raw text sorts
    ``...:45Z`` after ``...:45.123Z`` -- ``Z`` (0x5A) is greater than ``.``
    (0x2E) in ASCII, even though the plain-seconds instant is chronologically
    earlier. Parsing to an instant and re-deriving a single integer key fixes
    this everywhere the repository orders or bounds by timestamp.
    """
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() != _UTC_OFFSET:
        raise ValueError("stored timestamp is not UTC")
    return (
        parsed.toordinal() * 86_400 + parsed.hour * 3_600 + parsed.minute * 60 + parsed.second
    ) * 1_000_000 + parsed.microsecond


def _register_timestamp_sort_key(connection: sqlite3.Connection) -> None:
    """Register the shared timestamp-ordering function on *connection*.

    Registered on every read and write connection so a query never falls back
    to comparing raw RFC3339 text (see ``_timestamp_sort_key``).
    """
    connection.create_function("glassbox_timestamp_key", 1, _timestamp_sort_key, deterministic=True)


class Database:
    """An initialized SQLite database with required connection pragmas."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        self._operation_lock = RLock()
        # Registered here -- not only in open()/open_read_only() -- so every
        # Database, however its connection was constructed (e.g. the CLI's own
        # live-WAL read connection), can run the repository's timestamp-ordered
        # queries.
        _register_timestamp_sort_key(connection)

    @classmethod
    def open(cls, path: Path | str, *, busy_timeout_ms: int = 5_000) -> Database:
        """Open *path*, initialize the schema, and configure this connection."""
        if busy_timeout_ms < 0:
            raise ValueError("busy_timeout_ms must be non-negative")

        database_path = Path(path)
        database_path.parent.mkdir(parents=True, exist_ok=True)
        # The collector owns writes on a background thread after this factory returns.
        connection = sqlite3.connect(database_path, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
        try:
            _initialize_schema(connection)
            connection.commit()
            return cls(connection)
        except Exception:
            connection.close()
            raise

    @classmethod
    def open_read_only(cls, path: Path | str, *, busy_timeout_ms: int = 5_000) -> Database:
        """Open an existing, current-schema database without modifying it."""
        if busy_timeout_ms < 0:
            raise ValueError("busy_timeout_ms must be non-negative")

        database_path = Path(path)
        if not database_path.is_file():
            raise ReadOnlyDatabaseError(f"Glassbox database does not exist: {database_path}")

        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(
                f"{database_path.resolve().as_uri()}?mode=ro",
                uri=True,
                check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute(f"PRAGMA busy_timeout = {busy_timeout_ms}")
            schema_objects = _glassbox_schema_sql(connection)
        except sqlite3.Error as error:
            if connection is not None:
                connection.close()
            raise ReadOnlyDatabaseError(
                "Glassbox database cannot be opened read-only or has an unsupported schema."
            ) from error

        assert connection is not None
        if schema_objects == _current_schema_objects():
            return cls(connection)

        connection.close()
        if _is_pre_strict_schema(schema_objects):
            raise ReadOnlyDatabaseError(
                "Glassbox database uses the pre-strict schema; run a writer-capable "
                "Glassbox session first to migrate it."
            )
        raise ReadOnlyDatabaseError("Glassbox database has an unsupported schema.")

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        with self._operation_lock:
            self.connection.close()


def _initialize_schema(connection: sqlite3.Connection) -> None:
    # Each transition locks and probes again: another startup may have upgraded
    # the file after this dispatcher observed its predecessor fingerprint.
    while True:
        schema_objects = _glassbox_schema_sql(connection)
        if schema_objects == _current_schema_objects():
            return
        if not schema_objects:
            _apply_ordinary_migration(connection, "001_initial.sql", {}, _strict_schema_objects())
        elif _is_pre_strict_schema(schema_objects):
            _rebuild_pre_strict_schema(connection, _migration_sql("001_initial.sql"))
        elif schema_objects == _strict_schema_objects():
            _apply_ordinary_migration(
                connection, "002_feedback.sql", schema_objects, _released_p2_schema_objects()
            )
        elif schema_objects == _released_p2_schema_objects():
            _apply_judge_calibration_migration(connection)
        elif schema_objects == _released_p3a_schema_objects():
            _apply_ordinary_migration(
                connection,
                "004_drift_monitoring.sql",
                schema_objects,
                _released_p3b_schema_objects(),
            )
        elif schema_objects == _released_p3b_schema_objects():
            _apply_outcome_reconciliation_migration(connection)
        elif schema_objects == _released_p4_schema_objects():
            _apply_p3_p4_remediation_migration(connection)
        elif schema_objects == _released_post_remediation_schema_objects():
            _apply_ordinary_migration(
                connection,
                "007_counterfactual_prompts.sql",
                schema_objects,
                _released_007_schema_objects(),
            )
        elif schema_objects == _released_007_schema_objects():
            _apply_ordinary_migration(
                connection,
                "008_counterfactual_outcome_status.sql",
                schema_objects,
                _released_008_schema_objects(),
            )
        elif schema_objects == _released_008_schema_objects():
            _apply_ordinary_migration(
                connection,
                "009_counterfactual_execution_mode.sql",
                schema_objects,
                _released_009_schema_objects(),
            )
        elif schema_objects == _released_009_schema_objects():
            _apply_ordinary_migration(
                connection,
                "010_discord_deliveries.sql",
                schema_objects,
                _released_010_schema_objects(),
            )
        elif schema_objects == _released_010_schema_objects():
            _apply_day_end_timestamp_migration(connection)
        else:
            raise _unsupported_schema_error()


def _unsupported_schema_error() -> TimestampMigrationError:
    return TimestampMigrationError(
        "Cannot open this existing Glassbox database because it has an unsupported schema. "
        "Only the exact released pre-strict or current strict schema can be opened. Restore "
        "a complete backup or export and repair the database before reopening it."
    )


def _migration_needed(connection: sqlite3.Connection, predecessor: dict[str, str]) -> bool:
    """Validate the fingerprint under the write lock, tolerating later releases."""
    actual = _glassbox_schema_sql(connection)
    if actual == predecessor:
        return True
    releases = (
        _pre_strict_schema_objects(),
        _strict_schema_objects(),
        _released_p2_schema_objects(),
        _released_p3a_schema_objects(),
        _released_p3b_schema_objects(),
        _released_p4_schema_objects(),
        _released_post_remediation_schema_objects(),
        _released_007_schema_objects(),
        _released_008_schema_objects(),
        _released_009_schema_objects(),
        _released_010_schema_objects(),
        _current_schema_objects(),
    )
    predecessor_index = next((i for i, item in enumerate(releases) if item == predecessor), -1)
    if any(actual == item for item in releases[predecessor_index + 1 :]):
        return False
    raise _unsupported_schema_error()


def _apply_ordinary_migration(
    connection: sqlite3.Connection,
    filename: str,
    predecessor: dict[str, str],
    target: dict[str, str],
) -> None:
    """Commit all ordinary DDL together, or leave its predecessor unchanged."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        if _migration_needed(connection, predecessor):
            _execute_schema_statements(connection, _migration_sql(filename))
            if _glassbox_schema_sql(connection) != target:
                raise _unsupported_schema_error()
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _glassbox_schema_sql(connection: sqlite3.Connection) -> dict[str, str]:
    """Return DDL for every sqlite_master object using a reserved Glassbox name.

    An index or trigger shares SQLite's single schema-object namespace with
    table names without necessarily being attached to one of our tables (its
    tbl_name), so it is matched by its own name too. Any such collision ends
    up with the wrong SQL text for its reserved key, which correctly falls
    through _initialize_schema to the "unsupported schema" error instead of
    letting CREATE TABLE/INDEX crash with a raw OperationalError.
    """
    table_placeholders = ", ".join("?" for _ in _TABLES)
    reserved_name_placeholders = ", ".join("?" for _ in _SCHEMA_OBJECTS)
    rows = connection.execute(
        "SELECT name, sql FROM sqlite_master "
        "WHERE sql IS NOT NULL AND ("
        f"(type IN ('table', 'view') AND name IN ({reserved_name_placeholders})) "
        "OR (type IN ('index', 'trigger') "
        f"AND (tbl_name IN ({table_placeholders}) "
        f"OR name IN ({reserved_name_placeholders}))))",
        _SCHEMA_OBJECTS + _TABLES + _SCHEMA_OBJECTS,
    )
    return {name: sql for name, sql in rows if sql is not None}


def _is_pre_strict_schema(schema_objects: dict[str, str]) -> bool:
    return schema_objects == _pre_strict_schema_objects()


@lru_cache
def _pre_strict_schema_objects() -> dict[str, str]:
    """Return SQLite-normalized DDL for the complete released legacy schema."""
    return _released_schema_objects("000_pre_strict_initial.sql")


@lru_cache
def _strict_schema_objects() -> dict[str, str]:
    """Return SQLite-normalized DDL for the complete released strict schema."""
    return _released_schema_objects("001_initial.sql", _BASE_SCHEMA_OBJECTS)


@lru_cache
def _released_p2_schema_objects() -> dict[str, str]:
    """Return SQLite-normalized DDL for the complete released P2 schema.

    P2 is the strict schema plus the append-only ``feedback`` table, before the
    P3 judge-calibration columns existed.
    """
    return _strict_schema_objects() | _released_schema_objects("002_feedback.sql", ("feedback",))


@lru_cache
def _current_schema_objects() -> dict[str, str]:
    """Return the schema whose date checks cannot round into the following day."""
    previous = _released_010_schema_objects()
    rebuilt = tuple(
        name
        for name in previous
        if name in _TIMESTAMP_TABLES
        or name in _COUNTERFACTUAL_TRIGGERS + _DISCORD_TRIGGERS
        or name.startswith("idx_")
    )
    return previous | _released_schema_objects("011_day_end_timestamps.sql", rebuilt)


@lru_cache
def _released_010_schema_objects() -> dict[str, str]:
    """Return the exact released Discord-delivery schema."""
    return _released_009_schema_objects() | _released_schema_objects(
        "010_discord_deliveries.sql", _DISCORD_TABLES + _DISCORD_INDEXES + _DISCORD_TRIGGERS
    )


@lru_cache
def _released_009_schema_objects() -> dict[str, str]:
    previous = _released_008_schema_objects()
    connection = sqlite3.connect(":memory:")
    try:
        for filename in (
            "007_counterfactual_prompts.sql",
            "008_counterfactual_outcome_status.sql",
            "009_counterfactual_execution_mode.sql",
        ):
            _execute_schema_statements(connection, _migration_sql(filename))
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='counterfactual_runs'"
        ).fetchone()
        assert row is not None
        return previous | {"counterfactual_runs": row[0]}
    finally:
        connection.close()


@lru_cache
def _released_008_schema_objects() -> dict[str, str]:
    previous = _released_007_schema_objects()
    connection = sqlite3.connect(":memory:")
    try:
        _execute_schema_statements(connection, _migration_sql("007_counterfactual_prompts.sql"))
        _execute_schema_statements(
            connection, _migration_sql("008_counterfactual_outcome_status.sql")
        )
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='counterfactual_results'"
        ).fetchone()
        assert row is not None
        return previous | {"counterfactual_results": row[0]}
    finally:
        connection.close()


@lru_cache
def _released_007_schema_objects() -> dict[str, str]:
    return _released_post_remediation_schema_objects() | _released_schema_objects(
        "007_counterfactual_prompts.sql",
        _COUNTERFACTUAL_TABLES + _COUNTERFACTUAL_INDEXES + _COUNTERFACTUAL_TRIGGERS,
    )


@lru_cache
def _released_post_remediation_schema_objects() -> dict[str, str]:
    """Return the remediated schema with policy-scoped replay and drift checks."""
    previous = _released_p4_schema_objects().copy()
    previous.pop("idx_outcomes_source_id")
    return previous | _released_schema_objects(
        "006_p3_p4_remediation.sql",
        ("outcomes", "drift_runs", "drift_results", "idx_drift_runs_agent_created")
        + _REMEDIATION_INDEXES,
    )


@lru_cache
def _released_p4_schema_objects() -> dict[str, str]:
    """Return the exact released P4 outcome-reconciliation schema."""
    return _released_p3b_schema_objects() | _released_schema_objects(
        "005_outcome_reconciliation.sql", ("outcomes",) + _OUTCOME_INDEXES
    )


@lru_cache
def _released_p3b_schema_objects() -> dict[str, str]:
    """Return the exact released P3b drift-monitoring schema."""
    return _released_p3a_schema_objects() | _released_schema_objects(
        "004_drift_monitoring.sql", _DRIFT_TABLES + _DRIFT_INDEXES
    )


@lru_cache
def _released_p3a_schema_objects() -> dict[str, str]:
    """Return the exact released P3a judge-calibration schema."""
    return _released_p2_schema_objects() | _released_schema_objects(
        "003_judge_calibration.sql", _JUDGE_CALIBRATION_TABLES
    )


def _released_schema_objects(
    filename: str, object_names: tuple[str, ...] = _BASE_SCHEMA_OBJECTS
) -> dict[str, str]:
    schema = _migration_sql(filename)
    expected: dict[str, str] = {}
    for statement in _schema_statements(schema):
        normalized = _normalize_schema_sql(statement)
        for name in object_names:
            if normalized.startswith(_schema_prefix(name)):
                expected[name] = normalized
                break
    if set(expected) != set(object_names):
        raise RuntimeError("The checked-in pre-strict schema fingerprint is incomplete.")
    return expected


def _migration_sql(filename: str) -> str:
    return (Path(__file__).with_name("migrations") / filename).read_text(encoding="utf-8")


def _normalize_schema_sql(schema_sql: str) -> str:
    """Apply only SQLite's known DDL normalization to controlled SQL."""
    return schema_sql.strip().removesuffix(";").replace(" IF NOT EXISTS", "", 1)


def _schema_prefix(name: str) -> str:
    if name in _COUNTERFACTUAL_TRIGGERS + _DISCORD_TRIGGERS:
        return f"CREATE TRIGGER {name} "
    if name in _OUTCOME_INDEXES + _REMEDIATION_INDEXES + _DISCORD_INDEXES:
        return f"CREATE UNIQUE INDEX {name} "
    object_type = "TABLE" if name in _TABLES else "INDEX"
    return f"CREATE {object_type} {name} "


def _rebuild_pre_strict_schema(connection: sqlite3.Connection, schema_sql: str) -> None:
    """Atomically rebuild the released pre-strict schema with strict checks.

    Foreign keys are disabled only during the single rebuild transaction because
    every table is renamed before its replacement exists. A failed copy rolls
    back the renames as well as the replacement tables, leaving the legacy
    database intact for repair or export.
    """
    failed_table = "unknown"
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not _migration_needed(connection, _pre_strict_schema_objects()):
            connection.execute("COMMIT")
            return
        for table in _BASE_TABLES:
            connection.execute(f"ALTER TABLE {table} RENAME TO {_legacy_table_name(table)}")
        _execute_schema_statements(connection, schema_sql)
        for table in _BASE_TABLES:
            failed_table = table
            connection.execute(f"INSERT INTO {table} SELECT * FROM {_legacy_table_name(table)}")
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise TimestampMigrationError(
                "Cannot migrate the pre-strict Glassbox database because it contains "
                "foreign-key violations. Repair the legacy database before reopening it."
            )
        for table in _BASE_TABLES:
            connection.execute(f"DROP TABLE {_legacy_table_name(table)}")
        _execute_schema_statements(connection, schema_sql)
        connection.execute("COMMIT")
    except sqlite3.IntegrityError as error:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise TimestampMigrationError(
            "Cannot migrate the pre-strict Glassbox database: records in "
            f"{failed_table!r} violate strict UTC RFC3339 timestamp storage. "
            "Legacy tables and records were left unchanged; repair or export those records "
            "before reopening it."
        ) from error
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def _legacy_table_name(table: str) -> str:
    return f"{_LEGACY_TABLE_PREFIX}{table}"


def _apply_judge_calibration_migration(connection: sqlite3.Connection) -> None:
    """Atomically rebuild feedback/eval_runs/eval_results with P3 judge columns.

    Foreign keys are disabled only during this single rebuild transaction
    because eval_results references eval_runs, and both are renamed before
    their replacements exist. A failed copy rolls back the renames as well as
    the replacement tables, leaving the prior database intact for repair.
    Safe to run against empty tables (a fresh database) or populated ones (an
    upgrade from the released P2 schema): prior eval_runs rows become
    ``run_kind = 'deterministic'`` and prior eval_results rows get
    ``decision_id = NULL`` and ``self_judge_bypassed = 0``.
    """
    migration_sql = _migration_sql("003_judge_calibration.sql")
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not _migration_needed(connection, _released_p2_schema_objects()):
            connection.execute("COMMIT")
            return
        for table in _JUDGE_CALIBRATION_TABLES:
            connection.execute(
                f"ALTER TABLE {table} RENAME TO {_judge_calibration_legacy_table_name(table)}"
            )
        _execute_schema_statements(connection, migration_sql)
        connection.execute(
            f"""
            INSERT INTO feedback (
                feedback_id, decision_id, verdict, reason_code, free_text,
                corrected_recommendation, created_at, idempotency_key
            )
            SELECT
                feedback_id, decision_id, verdict, reason_code, free_text,
                corrected_recommendation, created_at, idempotency_key
            FROM {_judge_calibration_legacy_table_name("feedback")}
            """
        )
        connection.execute(
            f"""
            INSERT INTO eval_runs (
                eval_run_id, suite_id, suite_version, agent_version, run_at, run_kind
            )
            SELECT
                eval_run_id, suite_id, suite_version, agent_version, run_at, 'deterministic'
            FROM {_judge_calibration_legacy_table_name("eval_runs")}
            """
        )
        connection.execute(
            f"""
            INSERT INTO eval_results (
                eval_result_id, eval_run_id, case_id, assertion_name, passed, score,
                judge_rationale, run_at, decision_id, self_judge_bypassed
            )
            SELECT
                eval_result_id, eval_run_id, case_id, assertion_name, passed, score,
                judge_rationale, run_at, NULL, 0
            FROM {_judge_calibration_legacy_table_name("eval_results")}
            """
        )
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_errors:
            raise TimestampMigrationError(
                "Cannot migrate to the P3 judge-calibration schema because feedback, "
                "eval_runs, or eval_results contain foreign-key violations. Repair the "
                "database before reopening it."
            )
        for table in _JUDGE_CALIBRATION_TABLES:
            connection.execute(f"DROP TABLE {_judge_calibration_legacy_table_name(table)}")
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def _apply_day_end_timestamp_migration(connection: sqlite3.Connection) -> None:
    """Rebuild every table whose date check could reject the end of a day.

    ``date()`` on a full timestamp rounds ``23:59:59.999999`` into the next day
    on some SQLite builds. SQLite cannot alter a CHECK in place, so each table
    is renamed, recreated, and refilled with its rows and rowids. The legacy
    rename mode keeps other tables' foreign keys pointing at the original names.
    """
    migration_sql = _migration_sql("011_day_end_timestamps.sql")
    connection.execute("PRAGMA foreign_keys = OFF")
    connection.execute("PRAGMA legacy_alter_table = ON")
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not _migration_needed(connection, _released_010_schema_objects()):
            connection.execute("COMMIT")
            return
        for table in _TIMESTAMP_TABLES:
            connection.execute(f"ALTER TABLE {table} RENAME TO {_TIMESTAMP_TABLE_PREFIX}{table}")
        # Indexes and triggers still belong to the renamed tables, so this pass
        # creates only the new tables.
        _execute_schema_statements(connection, migration_sql)
        for table in _TIMESTAMP_TABLES:
            columns = ", ".join(
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            )
            connection.execute(
                f"INSERT INTO {table} (rowid, {columns}) "
                f"SELECT rowid, {columns} FROM {_TIMESTAMP_TABLE_PREFIX}{table}"
            )
        for table in _TIMESTAMP_TABLES:
            connection.execute(f"DROP TABLE {_TIMESTAMP_TABLE_PREFIX}{table}")
        _execute_schema_statements(connection, migration_sql)
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise TimestampMigrationError(
                "Cannot upgrade this Glassbox database because it contains foreign-key "
                "violations. Repair the database before reopening it."
            )
        if _glassbox_schema_sql(connection) != _current_schema_objects():
            raise _unsupported_schema_error()
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.execute("PRAGMA legacy_alter_table = OFF")
        connection.execute("PRAGMA foreign_keys = ON")


def _judge_calibration_legacy_table_name(table: str) -> str:
    return f"{_JUDGE_CALIBRATION_TABLE_PREFIX}{table}"


def _apply_outcome_reconciliation_migration(connection: sqlite3.Connection) -> None:
    """Atomically replace outcomes, preserving legacy rows without provenance."""
    legacy_table = "__glassbox_pre_outcome_reconciliation_outcomes"
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not _migration_needed(connection, _released_p3b_schema_objects()):
            connection.execute("COMMIT")
            return
        connection.execute(f"ALTER TABLE outcomes RENAME TO {legacy_table}")
        _execute_schema_statements(connection, _migration_sql("005_outcome_reconciliation.sql"))
        connection.execute(
            f"""
            INSERT INTO outcomes (
                outcome_id, decision_id, outcome_type, observed_at, horizon_days, value, label,
                source_id, reconciliation_policy_version, reconciliation_policy_hash
            )
            SELECT outcome_id, decision_id, outcome_type, observed_at, horizon_days, value, label,
                   NULL, NULL, NULL
            FROM {legacy_table}
            """
        )
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise TimestampMigrationError(
                "Cannot migrate to the P4 outcome-reconciliation schema because the database "
                "contains foreign-key violations. Repair the database before reopening it."
            )
        connection.execute(f"DROP TABLE {legacy_table}")
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def _apply_p3_p4_remediation_migration(connection: sqlite3.Connection) -> None:
    """Replace outcome/drift tables atomically while retaining audited history."""
    tables = ("outcomes", "drift_runs", "drift_results")
    prefix = "__glassbox_pre_p3_p4_remediation_"
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        if not _migration_needed(connection, _released_p4_schema_objects()):
            connection.execute("COMMIT")
            return
        connection.execute("DROP INDEX idx_outcomes_source_id")
        connection.execute("DROP INDEX idx_drift_runs_agent_created")
        for table in tables:
            connection.execute(f"ALTER TABLE {table} RENAME TO {prefix}{table}")
        _execute_schema_statements(connection, _migration_sql("006_p3_p4_remediation.sql"))
        connection.execute(f"INSERT INTO outcomes SELECT * FROM {prefix}outcomes")
        connection.execute(f"INSERT INTO drift_runs SELECT * FROM {prefix}drift_runs")
        connection.execute(
            f"""INSERT INTO drift_results SELECT *,
                CASE WHEN status = 'insufficient_data'
                     THEN 'legacy_reason_unavailable' ELSE NULL END
                FROM {prefix}drift_results"""
        )
        for table in reversed(tables):
            connection.execute(f"DROP TABLE {prefix}{table}")
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise TimestampMigrationError(
                "Cannot migrate the Glassbox outcome/drift schema because the database "
                "contains foreign-key violations. Repair the database before reopening it."
            )
        if _glassbox_schema_sql(connection) != _released_post_remediation_schema_objects():
            raise _unsupported_schema_error()
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.execute("PRAGMA foreign_keys = ON")


def _execute_schema_statements(connection: sqlite3.Connection, schema_sql: str) -> None:
    """Execute the controlled schema script without executescript's implicit commit."""
    for statement in _schema_statements(schema_sql):
        connection.execute(statement)


def _schema_statements(schema_sql: str) -> Iterator[str]:
    """Keep trigger bodies intact while splitting controlled migration scripts."""
    pending = ""
    for part in schema_sql.splitlines(keepends=True):
        pending += part
        if sqlite3.complete_statement(pending):
            yield pending.strip()
            pending = ""
    if pending.strip():
        if sqlite3.complete_statement(pending + ";"):
            yield pending.strip()
        else:
            raise RuntimeError("The checked-in schema contains an incomplete SQL statement.")
