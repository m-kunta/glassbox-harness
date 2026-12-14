"""Contract tests for the trusted-base drift evidence workflow."""

import json
import os
import subprocess
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_policy_and_example() -> None:
    from glassbox.eval.drift import default_policy_path, load_policy

    ci = ROOT / ".glassbox/ci"
    assert tomllib.loads((ci / "drift-gate-policy.toml").read_text()) == {
        "format_version": "drift_gate_policy_v1", "max_age_seconds": 604800,
        "expected_report_format": "drift_gate_report_v1",
        "expected_agent_name": "replenishment-triage", "expected_policy_version": "drift_v2",
        "expected_policy_hash": "2dba4bb7310bcf39427226e3302d1e8d9f4323e0ef25e02cc791d98d3873a4ec",
        "expected_signals": ["confidence", "decision_type"],
    }
    example = json.loads((ci / "drift-report.json.example").read_text())
    assert example["generated_at"] == "GENERATED_AT_UTC"
    assert example["policy_hash"] == load_policy(default_policy_path()).policy_hash
    gate_policy = tomllib.loads((ci / "drift-gate-policy.toml").read_text())
    assert gate_policy["expected_policy_hash"] == load_policy(default_policy_path()).policy_hash


def test_real_agent_report_is_accepted_and_synthetic_cohort_is_rejected(tmp_path: Path) -> None:
    from glassbox.eval.drift_gate import DriftGateError, verify_drift_gate_report

    ci = ROOT / ".glassbox/ci"
    report = json.loads((ci / "drift-report.json.example").read_text())
    now = datetime(2026, 11, 17, 12, tzinfo=UTC)
    report["generated_at"] = "2026-11-17T12:00:00Z"
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report))
    policy = ci / "drift-gate-policy.toml"
    assert verify_drift_gate_report(path, policy, clock=lambda: now).status == "insufficient_data"
    report["agent_name"] = "replenishment-triage-synthetic"
    path.write_text(json.dumps(report))
    with pytest.raises(DriftGateError):
        verify_drift_gate_report(path, policy, clock=lambda: now)


def test_workflow_uses_only_pinned_trusted_base_steps() -> None:
    workflow = yaml.load(
        (ROOT / ".github/workflows/drift-evidence-gate.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    assert workflow["on"]["push"] == {"branches": ["main"]}
    assert set(workflow["jobs"]) == {"drift-gate"}
    job = workflow["jobs"]["drift-gate"]
    assert "permissions" not in job
    steps = job["steps"]
    assert len(steps) == 4
    assert steps[0]["uses"] == "actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683"
    assert steps[0]["with"] == {
        "ref": "${{ github.event.pull_request.base.sha || github.sha }}",
        "persist-credentials": "false",
    }
    assert steps[1]["uses"] == "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065"
    assert steps[1]["with"] == {"python-version": "3.11"}
    assert steps[2]["run"] == "python -m pip install ."
    assert "uses" not in steps[3]
    assert "python -m glassbox drift verify-report" in steps[3]["run"]


def test_workflow_trust_and_missing_evidence(tmp_path: Path) -> None:
    text = (ROOT / ".github/workflows/drift-evidence-gate.yml").read_text()
    workflow = yaml.load(text, Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"pull_request_target", "push", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    steps = workflow["jobs"]["drift-gate"]["steps"]
    assert steps[0]["with"] == {"ref": "${{ github.event.pull_request.base.sha || github.sha }}",
                                "persist-credentials": "false"}
    for forbidden in ("secrets", "GLASSBOX_", "sqlite", "artifact", "cache", "discord",
                      "pull_request.head", "drift-report.json.example"):
        assert forbidden not in text
    summary = tmp_path / "summary"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", steps[-1]["run"]], cwd=tmp_path,
        env={**os.environ, "PATH": f"{ROOT / '.venv/bin'}:{os.environ.get('PATH', '')}",
             "PYTHONPATH": str(ROOT), "GITHUB_STEP_SUMMARY": str(summary)},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2
    assert result.stderr == "glassbox: unable to verify drift report\n"
    assert "Refresh" in summary.read_text()


@pytest.mark.parametrize(
    ("status", "reason", "age_days", "expected_exit", "neutral"),
    [("healthy", None, 0, 0, False), ("drift_detected", None, 0, 1, False),
     ("insufficient_data", "recent_window_too_small", 0, 0, True),
     ("healthy", None, 8, 2, False), ("healthy", None, -1, 2, False)],
)
def test_workflow_preserves_status_and_summary(
    tmp_path: Path, status: str, reason: str | None, age_days: int,
    expected_exit: int, neutral: bool
) -> None:
    ci = tmp_path / ".glassbox" / "ci"
    ci.mkdir(parents=True)
    (ci / "drift-gate-policy.toml").write_text(
        (ROOT / ".glassbox/ci/drift-gate-policy.toml").read_text()
    )
    report = {
        "format_version": "drift_gate_report_v1",
        "generated_at": (datetime.now(UTC) - timedelta(days=age_days)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "agent_name": "replenishment-triage", "policy_version": "drift_v2",
        "policy_hash": "2dba4bb7310bcf39427226e3302d1e8d9f4323e0ef25e02cc791d98d3873a4ec",
        "baseline_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
        "status": status, "reason": reason,
        "signals": [
            {"name": name, "status": status, "reason": reason,
             "baseline_count": 500, "recent_count": 200}
            for name in ("confidence", "decision_type")
        ],
    }
    (ci / "drift-report.json").write_text(json.dumps(report))
    workflow = yaml.load(
        (ROOT / ".github/workflows/drift-evidence-gate.yml").read_text(),
        Loader=yaml.BaseLoader,
    )
    summary = tmp_path / "summary"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", workflow["jobs"]["drift-gate"]["steps"][-1]["run"]],
        cwd=tmp_path, env={**os.environ,
                          "PATH": f"{ROOT / '.venv/bin'}:{os.environ.get('PATH', '')}",
                          "PYTHONPATH": str(ROOT), "GITHUB_STEP_SUMMARY": str(summary)},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == expected_exit
    if expected_exit == 2:
        assert result.stderr == "glassbox: unable to verify drift report\n"
        assert (tmp_path / "drift-gate-result.json").read_text() == ""
        assert "Refresh" in summary.read_text()
    else:
        assert result.stderr == ""
        assert json.loads((tmp_path / "drift-gate-result.json").read_text())["status"] == status
    assert ("Neutral: insufficient data" in summary.read_text()) is neutral
