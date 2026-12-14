"""The code-quality workflow tests the proposed code without credentials."""

from pathlib import Path

import yaml


def test_quality_workflow_runs_checks_on_proposed_code() -> None:
    path = Path(__file__).resolve().parents[1] / ".github/workflows/code-quality.yml"
    workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    assert set(workflow["on"]) == {"pull_request", "push", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["jobs"]["quality"]["runs-on"] == "macos-latest"
    steps = workflow["jobs"]["quality"]["steps"]
    assert steps[0]["uses"] == "actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683"
    assert steps[0]["with"] == {"persist-credentials": "false"}
    assert steps[1]["uses"] == "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065"
    assert steps[1]["with"]["python-version"] == "3.11"
    commands = [step["run"] for step in steps if "run" in step]
    assert commands == [
        "python -m pip install -e '.[dev]'",
        "python -m pytest -q",
        "ruff check .",
        "mypy glassbox",
        "lint-imports",
    ]
