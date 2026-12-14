"""Pure outcome reconciliation contracts, policies, and reports."""

import hashlib
import json
import sqlite3
import tomllib
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from glassbox.eval.reconciliation import (
    ImportSummary,
    OutcomeInput,
    ReconciliationDecisionSource,
    ReconciliationError,
    ReconciliationOutcomeSource,
    ReconciliationPolicy,
    RejectedOutcome,
    calculate_report,
    default_policy_path,
    derive_label,
    load_policy,
    parse_jsonl,
)
from glassbox.events import DecisionEvent, TraceEvent
from glassbox.store import Database, Repository

AS_OF = datetime(2026, 10, 5, tzinfo=UTC)
POLICY = """policy_version = "reconciliation_v1"
maturity_days = 30

[[rules]]
agent_name = "replenishment-triage"
decision_type = "triage"
outcome_type = "stockout_occurred"
recommendation_pointer = "/action"
positive_recommendation_values = ["expedite", "order"]
outcome_pointer = "/occurred"
positive_outcome_value = true
"""
DECISION_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAX"
SECOND_DECISION_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAY"


def seed_outcomes_database(path: Path) -> None:
    database = Database.open(path)
    try:
        repository = Repository(database)
        repository.write_event(
            TraceEvent(
                trace_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                agent_name="replenishment-triage",
                agent_version="test",
                started_at=AS_OF - timedelta(days=31),
                environment="dev",
            )
        )
        for decision_id in (DECISION_ID, SECOND_DECISION_ID):
            repository.write_event(
                DecisionEvent(
                    decision_id=decision_id,
                    trace_id="01ARZ3NDEKTSV4RRFFQ69G5FAV",
                    agent_name="replenishment-triage",
                    agent_version="test",
                    entity_type="exception",
                    entity_id="private-entity",
                    decision_type="triage",
                    recommendation={"action": "order"},
                    rationale="private-recommendation",
                    rationale_citations=(),
                    confidence=0.8,
                    alternatives_considered=(),
                    decided_at=AS_OF - timedelta(days=30),
                )
            )
    finally:
        database.close()


def test_outcomes_import_commits_valid_rows_and_orders_safe_rejects(tmp_path: Path, policy):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text("\n".join([
        json_row(),
        json_row(source_id="unknown", decision_id="01ARZ3NDEKTSV4RRFFQ69G5FAZ"),
        '{"private-source-payload":',
        json_row(),
        json_row(decision_id=SECOND_DECISION_ID, value={"occurred": False}),
    ]) + "\n")
    rejects.write_text("old artifact")

    summary = import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF)

    assert summary == ImportSummary(accepted=1, replayed=1, rejected=3)
    assert [json.loads(line) for line in rejects.read_text().splitlines()] == [
        {"line": 2, "source_id": "unknown", "reason": "unknown_decision"},
        {"line": 3, "source_id": None, "reason": "malformed_json"},
        {"line": 5, "source_id": "stockout-1", "reason": "source_id_conflict"},
    ]
    assert "private" not in rejects.read_text()
    assert not rejects.with_name(".rejects.jsonl.tmp").exists()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 1
        assert connection.execute(
            "SELECT label, reconciliation_policy_hash FROM outcomes"
        ).fetchone() == ("tp", policy.policy_hash)


def test_outcomes_import_replay_replaces_rejects_with_empty_file(tmp_path: Path, policy):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n")
    assert import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF).accepted == 1
    rejects.write_text("old rejects")
    assert import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF) == (
        ImportSummary(0, 1, 0)
    )
    assert rejects.read_bytes() == b""


@pytest.mark.parametrize(
    ("urgency", "occurred", "label"),
    [("CRITICAL", True, "tp"), ("HIGH", True, "tp"), ("HIGH", False, "fp"),
     ("MEDIUM", True, "fn"), ("LOW", False, "tn")],
)
def test_reconciliation_v2_classifies_urgency(urgency, occurred, label):
    path = default_policy_path().with_name("reconciliation_v2.toml")
    assert path.is_file(), "the v2 urgency policy must be packaged"
    policy = load_policy(path)
    assert policy.policy_version == "reconciliation_v2"
    assert policy.maturity_days == 30
    assert policy.policy_hash != load_policy(path.with_name("reconciliation_v1.toml")).policy_hash
    assert policy == load_policy(default_policy_path())
    assert derive_label(
        policy, decision(recommendation={"urgency": urgency, "action": "arbitrary prose"}),
        outcome(value={"occurred": occurred}),
    ) == label


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"observed_at": "2026-09-04T23:59:59.999999Z"}, "observed_before_decision"),
        ({"observed_at": "2026-10-05T00:00:00.000001Z"}, "observed_after_horizon"),
        ({"horizon_days": 29}, "horizon_mismatch"),
    ],
)
def test_outcomes_import_rejects_decision_relative_time(
    tmp_path: Path, policy, changes, reason
):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row(**changes) + "\n")
    assert import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF) == (
        ImportSummary(0, 0, 1)
    )
    assert json.loads(rejects.read_text()) == {
        "line": 1, "source_id": "stockout-1", "reason": reason,
    }
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 0


@pytest.mark.parametrize("observed_at", ["2026-09-05T00:00:00Z", "2026-10-05T00:00:00Z"])
def test_outcomes_import_accepts_inclusive_horizon_boundaries(tmp_path: Path, policy, observed_at):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row(observed_at=observed_at) + "\n")
    assert import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF) == (
        ImportSummary(1, 0, 0)
    )
    assert rejects.read_bytes() == b""


@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_outcomes_import_rejects_input_alias_before_database_creation(
    tmp_path: Path, policy, alias
):
    from glassbox.eval.reconciliation import import_outcomes

    input_path = tmp_path / "input.jsonl"
    input_path.write_text(json_row() + "\n")
    rejects = input_path if alias == "same" else tmp_path / "rejects.jsonl"
    if alias == "symlink":
        rejects.symlink_to(input_path)
    elif alias == "hardlink":
        rejects.hardlink_to(input_path)
    database_path = tmp_path / "missing.sqlite3"
    with pytest.raises(ReconciliationError, match="invalid_paths"):
        import_outcomes(database_path, input_path, rejects, policy, clock=lambda: AS_OF)
    assert not database_path.exists()
    assert input_path.read_text() == json_row() + "\n"


@pytest.mark.parametrize("failure", ["missing_input", "reject_directory", "missing_parent"])
def test_outcomes_import_preflights_io_before_database_creation(tmp_path: Path, policy, failure):
    from glassbox.eval.reconciliation import import_outcomes

    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    if failure != "missing_input":
        input_path.write_text(json_row() + "\n")
    if failure == "reject_directory":
        rejects.mkdir()
    elif failure == "missing_parent":
        rejects = tmp_path / "absent" / "rejects.jsonl"
    path = tmp_path / "missing.sqlite3"
    with pytest.raises(OSError):
        import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF)
    assert not path.exists()


def test_outcomes_import_invalid_policy_fails_before_io(tmp_path: Path, policy):
    from glassbox.eval.reconciliation import import_outcomes

    with pytest.raises(ReconciliationError, match="invalid_policy"):
        import_outcomes(
            tmp_path / "missing.sqlite3", tmp_path / "absent", tmp_path / "rejects.jsonl",
            replace(policy, maturity_days=0), clock=lambda: AS_OF,
        )
    assert list(tmp_path.glob("*.sqlite3")) == []
    assert not (tmp_path / ".rejects.jsonl.tmp").exists()


def test_outcomes_report_captures_clock_once_and_never_writes(tmp_path: Path, policy):
    from glassbox.eval.reconciliation import run_reconciliation_report

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    before = path.read_bytes()
    calls = []

    def clock():
        calls.append(True)
        return AS_OF

    report = run_reconciliation_report(path, policy, clock=clock)
    assert calls == [True]
    assert report.as_of == AS_OF
    assert report.totals.mature == 2
    assert report.totals.labelled == 0
    assert report.totals.precision is report.totals.recall is None
    assert path.read_bytes() == before
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM eval_runs").fetchone()[0] == 0


@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_outcomes_import_reject_artifact_cannot_replace_database(tmp_path: Path, policy, alias):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    before = path.read_bytes()
    input_path = tmp_path / "input.jsonl"
    input_path.write_text(json_row() + "\n")
    rejects = path if alias == "same" else tmp_path / "rejects.jsonl"
    if alias == "symlink":
        rejects.symlink_to(path)
    elif alias == "hardlink":
        rejects.hardlink_to(path)
    with pytest.raises(ReconciliationError, match="invalid_paths"):
        import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF)
    assert path.read_bytes() == before


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
@pytest.mark.parametrize("database_alias", [False, True])
@pytest.mark.parametrize(
    ("artifact", "alias"),
    [
        ("rejects", "same"), ("rejects", "symlink"), ("rejects", "hardlink"),
        ("input", "same"), ("input", "symlink"), ("input", "hardlink"),
        ("temporary", "symlink"), ("temporary", "hardlink"),
    ],
)
def test_outcomes_import_protects_live_sqlite_sidecars(
    tmp_path: Path, policy, suffix, database_alias, artifact, alias
):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    live = Database.open(path)
    try:
        live.connection.execute("PRAGMA wal_autocheckpoint = 0")
        live.connection.execute("UPDATE decisions SET entity_id = 'live-wal-marker'")
        live.connection.commit()
        protected = [path, Path(f"{path}-wal"), Path(f"{path}-shm")]
        before = {item: item.read_bytes() for item in protected}
        assert before[Path(f"{path}-wal")]
        database_path = path
        if database_alias:
            database_path = tmp_path / "database-alias.sqlite3"
            database_path.symlink_to(path)
        input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
        input_path.write_text("invalid JSON\n")
        rejects.write_text("old complete artifact")
        target = Path(f"{path}{suffix}")
        candidate = (
            rejects.with_name(".rejects.jsonl.tmp") if artifact == "temporary"
            else tmp_path / "artifact-alias"
        )
        if alias == "same":
            candidate = target
        elif alias == "symlink":
            candidate.symlink_to(target)
        else:
            candidate.hardlink_to(target)
        if artifact == "input":
            input_path = candidate
        elif artifact == "rejects":
            rejects = candidate

        with pytest.raises(ReconciliationError, match="invalid_paths"):
            import_outcomes(database_path, input_path, rejects, policy, clock=lambda: AS_OF)

        assert {item: item.read_bytes() for item in protected} == before
        assert live.connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert live.connection.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 0
        assert live.connection.execute("SELECT entity_id FROM decisions").fetchone()[0] == (
            "live-wal-marker"
        )
    finally:
        live.close()


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_outcomes_import_protects_sidecar_paths_before_database_creation(
    tmp_path: Path, policy, suffix
):
    from glassbox.eval.reconciliation import import_outcomes

    database_path = tmp_path / "missing.sqlite3"
    input_path = tmp_path / "input.jsonl"
    input_path.write_text("invalid JSON\n")
    rejects = Path(f"{database_path}{suffix}")

    with pytest.raises(ReconciliationError, match="invalid_paths"):
        import_outcomes(database_path, input_path, rejects, policy, clock=lambda: AS_OF)

    assert not database_path.exists()
    assert not rejects.exists()
    assert not rejects.with_name(f".{rejects.name}.tmp").exists()


@pytest.mark.parametrize("existing_database", [False, True])
def test_outcomes_import_temporary_reject_path_cannot_alias_database(
    tmp_path: Path, policy, existing_database
):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / ".rejects.jsonl.tmp"
    if existing_database:
        seed_outcomes_database(path)
    before = path.read_bytes() if existing_database else None
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n")
    rejects.write_text("old complete artifact")

    with pytest.raises(ReconciliationError, match="invalid_paths"):
        import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF)

    assert rejects.read_text() == "old complete artifact"
    assert input_path.read_text() == json_row() + "\n"
    if existing_database:
        assert path.read_bytes() == before
    else:
        assert not path.exists()


def test_outcomes_import_temporary_reject_path_detects_database_symlink(
    tmp_path: Path, policy
):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    path.symlink_to(tmp_path / ".rejects.jsonl.tmp")
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n")
    rejects.write_text("old complete artifact")
    with pytest.raises(ReconciliationError, match="invalid_paths"):
        import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF)
    assert rejects.read_text() == "old complete artifact"
    assert path.is_symlink()
    assert not path.exists()
    assert not (tmp_path / ".rejects.jsonl.tmp").exists()


@pytest.mark.parametrize("horizon", [2**63, 10**100])
def test_outcomes_import_rejects_horizon_overflow_per_line(tmp_path: Path, policy, horizon):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text("\n".join([
        json_row(),
        json_row(source_id="overflow", horizon_days=horizon),
        json_row(source_id="boundary", horizon_days=2**63 - 1),
    ]) + "\n")

    assert import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF) == (
        ImportSummary(1, 0, 2)
    )
    assert [json.loads(line) for line in rejects.read_text().splitlines()] == [
        {"line": 2, "source_id": "overflow", "reason": "invalid_shape"},
        {"line": 3, "source_id": "boundary", "reason": "horizon_mismatch"},
    ]
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 1
        assert connection.execute(
            "SELECT horizon_days FROM outcomes WHERE source_id = 'boundary'"
        ).fetchone() is None


def test_outcomes_import_keeps_prior_rejects_until_atomic_replace(
    tmp_path: Path, policy, monkeypatch
):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n")
    rejects.write_text("old complete artifact")
    original = Repository.record_outcome

    def record(repository, submission):
        assert rejects.read_text() == "old complete artifact"
        assert rejects.with_name(".rejects.jsonl.tmp").exists()
        return original(repository, submission)

    monkeypatch.setattr(Repository, "record_outcome", record)
    assert import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF).accepted == 1
    assert rejects.read_text() == ""


def test_outcomes_import_operational_failure_aborts_and_preserves_prior_commits(
    tmp_path: Path, policy, monkeypatch
):
    from glassbox.eval.reconciliation import import_outcomes

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n" + json_row(source_id="second") + "\n")
    rejects.write_text("old complete artifact")
    original = Repository.record_outcome

    def record(repository, submission):
        if submission.source_id == "second":
            raise sqlite3.OperationalError("private-database-error")
        return original(repository, submission)

    monkeypatch.setattr(Repository, "record_outcome", record)
    with pytest.raises(sqlite3.OperationalError):
        import_outcomes(path, input_path, rejects, policy, clock=lambda: AS_OF)
    assert rejects.read_text() == "old complete artifact"
    assert not rejects.with_name(".rejects.jsonl.tmp").exists()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 1


@pytest.fixture
def policy(tmp_path: Path) -> ReconciliationPolicy:
    path = tmp_path / "policy.toml"
    path.write_text(POLICY)
    return load_policy(path)


def decision(**changes: object) -> ReconciliationDecisionSource:
    return replace(
        ReconciliationDecisionSource(
            decision_id=DECISION_ID,
            agent_name="replenishment-triage",
            decision_type="triage",
            recommendation={"action": "order"},
            decided_at=AS_OF - timedelta(days=31),
        ),
        **changes,
    )


def outcome(**changes: object) -> OutcomeInput:
    return replace(
        OutcomeInput(
            line_number=1,
            source_id="stockout-1",
            decision_id=DECISION_ID,
            outcome_type="stockout_occurred",
            observed_at=AS_OF,
            horizon_days=30,
            value={"occurred": True},
        ),
        **changes,
    )


def stored_outcome(policy: ReconciliationPolicy, label: str, **changes: object):
    return replace(
        ReconciliationOutcomeSource(
            outcome_id="01ARZ3NDEKTSV4RRFFQ69G5FAY",
            outcome_type="stockout_occurred",
            observed_at=AS_OF,
            label=label,
            reconciliation_policy_hash=policy.policy_hash,
            reconciliation_policy_version=policy.policy_version,
        ),
        **changes,
    )


@pytest.mark.parametrize(
    ("action", "occurred", "label"),
    [("order", True, "tp"), ("order", False, "fp"), ("hold", True, "fn"), ("hold", False, "tn")],
)
def test_rule_derives_every_confusion_matrix_label(policy, action, occurred, label):
    assert (
        derive_label(
            policy,
            decision(recommendation={"action": action}),
            outcome(value={"occurred": occurred}),
        )
        == label
    )


def test_policy_rejects_zero_and_ambiguous_rules(tmp_path: Path, policy):
    path = tmp_path / "invalid.toml"
    path.write_text('policy_version = "v1"\nmaturity_days = 30\nrules = []')
    with pytest.raises(ReconciliationError, match="invalid_policy"):
        load_policy(path)
    path.write_text(POLICY + POLICY[POLICY.index("[[rules]]") :])
    with pytest.raises(ReconciliationError, match="invalid_policy"):
        load_policy(path)
    with pytest.raises(ReconciliationError, match="no_matching_rule"):
        derive_label(policy, decision(agent_name="unknown"), outcome())
    with pytest.raises(ReconciliationError, match="ambiguous_rule"):
        derive_label(replace(policy, rules=policy.rules * 2), decision(), outcome())


def test_policy_rejects_duplicate_decision_pair_with_different_outcome_types(tmp_path: Path):
    path = tmp_path / "ambiguous.toml"
    second_rule = POLICY[POLICY.index("[[rules]]"):].replace(
        'outcome_type = "stockout_occurred"', 'outcome_type = "delivery_occurred"'
    )
    path.write_text(POLICY + second_rule)

    with pytest.raises(ReconciliationError, match="invalid_policy"):
        load_policy(path)


@pytest.mark.parametrize(
    "change",
    [
        ("maturity_days = 30", "maturity_days = 0"),
        ("maturity_days = 30", "maturity_days = true"),
        ("maturity_days = 30", "maturity_days = 999999999999999999999"),
        ('policy_version = "reconciliation_v1"', 'policy_version = " "'),
        ('agent_name = "replenishment-triage"', 'agent_name = ""'),
        (
            'positive_recommendation_values = ["expedite", "order"]',
            "positive_recommendation_values = []",
        ),
        (
            'positive_recommendation_values = ["expedite", "order"]',
            'positive_recommendation_values = [{action = "order"}]',
        ),
        ("positive_outcome_value = true", "positive_outcome_value = [true]"),
        ("positive_outcome_value = true", "positive_outcome_value = nan"),
        ("positive_outcome_value = true", 'positive_outcome_value = ""'),
        (
            'positive_recommendation_values = ["expedite", "order"]',
            'positive_recommendation_values = [" "]',
        ),
        ('recommendation_pointer = "/action"', 'recommendation_pointer = ["action"]'),
        ('recommendation_pointer = "/action"', 'recommendation_pointer = "action"'),
        ('recommendation_pointer = "/action"', 'recommendation_pointer = "/~2"'),
        ('policy_version = "reconciliation_v1"', 'unknown = "private"'),
        ('outcome_type = "stockout_occurred"', 'unknown_rule = "private"'),
    ],
)
def test_policy_validation_is_strict(tmp_path: Path, change):
    path = tmp_path / "invalid.toml"
    path.write_text(POLICY.replace(*change))
    with pytest.raises(ReconciliationError, match="invalid_policy"):
        load_policy(path)


def test_policy_hash_is_canonical_and_default_policy_is_versioned(tmp_path: Path, policy):
    path = tmp_path / "formatted.toml"
    path.write_text("# Different formatting\n" + POLICY + "\n")
    assert load_policy(path) == policy
    canonical = json.dumps(tomllib.loads(POLICY), sort_keys=True, separators=(",", ":"))
    assert policy.policy_hash == hashlib.sha256(canonical.encode()).hexdigest()
    assert load_policy(default_policy_path()).policy_version == "reconciliation_v2"
    with pytest.raises(FrozenInstanceError):
        policy.maturity_days = 2


@pytest.mark.parametrize("recommendation", [{}, {"action": []}, {"action": {}}, ["order"]])
def test_pointer_rejects_missing_or_non_scalar_target(policy, recommendation):
    with pytest.raises(ReconciliationError, match="invalid_pointer"):
        derive_label(policy, decision(recommendation=recommendation), outcome())


def test_pointer_decodes_rfc6901_tokens_and_accepts_scalar_root(policy):
    rule = replace(policy.rules[0], recommendation_pointer="/a~1b/~0/", outcome_pointer="")
    assert (
        derive_label(
            replace(policy, rules=(rule,)),
            decision(recommendation={"a/b": {"~": {"": "order"}}}),
            outcome(value=True),
        )
        == "tp"
    )
    with pytest.raises(ReconciliationError, match="invalid_pointer"):
        derive_label(replace(policy, rules=(rule,)), decision(), outcome(value=[]))


def test_scalars_compare_by_json_type(policy):
    rule = replace(policy.rules[0], positive_recommendation_values=(True,))
    policy = replace(policy, rules=(rule,))
    assert derive_label(policy, decision(recommendation={"action": 1}), outcome()) == "fn"
    assert (
        derive_label(
            policy, decision(recommendation={"action": True}), outcome(value={"occurred": 1})
        )
        == "fp"
    )
    rule = replace(rule, positive_recommendation_values=(1,), positive_outcome_value=1)
    assert (
        derive_label(
            replace(policy, rules=(rule,)),
            decision(recommendation={"action": 1.0}),
            outcome(value={"occurred": 1.0}),
        )
        == "tp"
    )


def json_row(**changes: object) -> str:
    row = {
        "source_id": "stockout-1",
        "decision_id": DECISION_ID,
        "outcome_type": "stockout_occurred",
        "observed_at": "2026-10-05T00:00:00Z",
        "horizon_days": 30,
        "value": {"occurred": True},
    }
    row.update(changes)
    return json.dumps(row)


def test_jsonl_parser_keeps_line_number_and_safe_reason():
    parsed = parse_jsonl(
        [
            "\n",
            json_row(),
            '{"source_id": "secret",',
            json_row(source_id="erp-event", horizon_days=-1),
            json_row(observed_at="private-invalid-time"),
            "[]",
        ]
    )
    assert parsed[0] == outcome(line_number=2)
    assert parsed[1:] == (
        RejectedOutcome(3, None, "malformed_json"),
        RejectedOutcome(4, "erp-event", "invalid_shape"),
        RejectedOutcome(5, "stockout-1", "invalid_timestamp"),
        RejectedOutcome(6, None, "invalid_shape"),
    )
    assert "private" not in repr(parsed[1:])
    assert parsed[1].to_dict() == {"line_number": 3, "source_id": None, "reason": "malformed_json"}


@pytest.mark.parametrize(
    "changes",
    [
        {"source_id": ""},
        {"source_id": 12},
        {"decision_id": ""},
        {"decision_id": "not-a-ulid"},
        {"outcome_type": " "},
        {"horizon_days": True},
        {"horizon_days": 1.1},
        {"unknown": "private"},
        {"value": float("nan")},
        {"value": {"amount": float("inf")}},
    ],
)
def test_jsonl_rejects_invalid_shapes(changes):
    assert parse_jsonl([json_row(**changes)]) == (
        RejectedOutcome(1, "stockout-1" if "source_id" not in changes else None, "invalid_shape"),
    )


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-10-05",
        "2026-10-05T00:00:00",
        "2026-10-05T00:00:00-04:00",
        "2026-10-05 00:00:00Z",
        "2026-02-30T00:00:00Z",
        1,
    ],
)
def test_jsonl_rejects_invalid_utc_timestamps(timestamp):
    assert parse_jsonl([json_row(observed_at=timestamp)])[0].reason == "invalid_timestamp"


@pytest.mark.parametrize("offset", ["Z", "+00:00"])
def test_jsonl_rejects_distinct_submicrosecond_timestamps(offset):
    rows = [
        json_row(observed_at=f"2026-10-05T00:00:00.{fraction}{offset}")
        for fraction in ("1234561", "1234562", "123456000001")
    ]

    assert parse_jsonl(rows) == tuple(
        RejectedOutcome(number, "stockout-1", "invalid_timestamp")
        for number in range(1, 4)
    )


@pytest.mark.parametrize("fraction", ["1", "12", "123", "1234", "12345", "123456", "123456000"])
def test_jsonl_preserves_exact_microsecond_timestamp_precision(fraction):
    parsed = parse_jsonl([json_row(observed_at=f"2026-10-05T00:00:00.{fraction}Z")])[0]

    assert isinstance(parsed, OutcomeInput)
    assert parsed.observed_at == AS_OF.replace(microsecond=int(fraction[:6].ljust(6, "0")))


@pytest.mark.parametrize(
    "changes",
    [
        {"source_id": "\ud800"},
        {"outcome_type": "stockout_\udfff"},
        {"value": {"occurred": True, "notes": "\ud800"}},
        {"value": {"occurred": True, "\udfff": "private"}},
        {"value": {"occurred": True, "nested": ["\ud800"]}},
        {"\ud800": "private"},
    ],
)
def test_jsonl_rejects_lone_surrogates_in_all_strings(changes):
    assert parse_jsonl([json_row(**changes)]) == (
        RejectedOutcome(1, None if "source_id" in changes else "stockout-1", "invalid_shape"),
    )


def test_jsonl_accepts_utc_offsets_fractional_seconds_and_json_values():
    for value in [None, True, 1, 1.5, "value", [], {}]:
        parsed = parse_jsonl([json_row(observed_at="2026-10-05T00:00:00.123+00:00", value=value)])
        assert isinstance(parsed[0], OutcomeInput)
        assert parsed[0].observed_at == AS_OF.replace(microsecond=123000)
        assert parsed[0].value == value
    assert parse_jsonl([]) == ()


def test_report_excludes_young_decisions_and_uses_null_denominators(policy):
    source = [
        decision(outcomes=(stored_outcome(policy, label),)) for label in ("tp", "fp", "tn", "fn")
    ]
    source += [
        decision(has_effective_override=True),
        decision(
            decided_at=AS_OF - timedelta(days=29),
            outcomes=(stored_outcome(policy, "tp"),),
            has_effective_override=True,
        ),
    ]
    report = calculate_report(policy, source, as_of=AS_OF)
    metrics = report.to_dict()["totals"]
    assert metrics == {
        "mature": 5,
        "labelled": 4,
        "coverage": 0.8,
        "tp": 1,
        "fp": 1,
        "tn": 1,
        "fn": 1,
        "precision": 0.5,
        "recall": 0.5,
        "overrides": 1,
        "override_rate": 0.2,
    }
    assert report.to_dict()["by_decision_type"]["triage"] == metrics
    assert report.to_dict()["by_agent_name"]["replenishment-triage"]["triage"] == metrics
    empty = calculate_report(policy, [], as_of=AS_OF).to_dict()["totals"]
    assert empty["coverage"] is empty["precision"] is empty["recall"] is None
    assert empty["override_rate"] is None
    negative = calculate_report(
        policy, [decision(outcomes=(stored_outcome(policy, "tn"),))], as_of=AS_OF
    ).to_dict()["totals"]
    assert negative["precision"] is negative["recall"] is None
    json.dumps(report.to_dict(), allow_nan=False)


def test_report_keeps_policy_hash_cohorts_separate_and_uses_latest_outcome(policy):
    outcomes = (
        stored_outcome(policy, "tp", observed_at=AS_OF - timedelta(days=2)),
        stored_outcome(policy, "fn", outcome_id="a", observed_at=AS_OF - timedelta(days=1)),
        stored_outcome(policy, "fp", outcome_id="b", observed_at=AS_OF - timedelta(days=1)),
        stored_outcome(policy, "tn", reconciliation_policy_hash="other"),
        stored_outcome(policy, "tn", outcome_type="other"),
    )
    report = calculate_report(policy, [decision(outcomes=outcomes)], as_of=AS_OF).to_dict()
    assert report["totals"]["fp"] == 1
    assert report["totals"]["tp"] == report["totals"]["tn"] == report["totals"]["fn"] == 0
    assert report["policy_version"] == policy.policy_version
    assert report["policy_hash"] == policy.policy_hash
    assert report["as_of"] == AS_OF.isoformat()
    assert report["maturity_days"] == 30


def test_report_boundary_grouping_and_unsupported_decisions(policy):
    source = [
        decision(decided_at=AS_OF - timedelta(days=30), has_effective_override=True),
        decision(decision_type="other", has_effective_override=False),
    ]
    report = calculate_report(policy, source, as_of=AS_OF).to_dict()
    assert report["totals"]["mature"] == 2
    assert report["by_decision_type"]["triage"]["override_rate"] == 1
    assert report["by_decision_type"]["other"]["override_rate"] == 0


@pytest.mark.parametrize(
    "as_of", [AS_OF.replace(tzinfo=None), AS_OF.astimezone(timezone(timedelta(hours=1)))]
)
def test_report_requires_utc_as_of(policy, as_of):
    with pytest.raises(ReconciliationError, match="invalid_timestamp"):
        calculate_report(policy, [], as_of=as_of)


def test_import_summary_serializes_counts():
    assert ImportSummary(accepted=2, replayed=1, rejected=3).to_dict() == {
        "accepted": 2,
        "replayed": 1,
        "rejected": 3,
    }
