from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from glassbox.events import DecisionEvent, EvidenceEvent, SpanEvent, TraceEvent
from glassbox.store import Database, Repository

TRACE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
SPAN_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAW"
DECISION_ID = "01ARZ3NDEKTSV4RRFFQ69G5FAX"
TIMESTAMP = datetime(2026, 8, 22, 14, 30, 45, tzinfo=UTC)
LEGACY_DRIFT_POLICY_ARGS = [
    "--policy", str(Path(__file__).resolve().parents[1] / "glassbox/eval/policies/drift_v1.toml")
]
DRIFT_WINDOW_ARGS = ["--start", "2026-01-01T00:00:00Z", "--end", "2026-06-01T00:00:00Z"]


@pytest.fixture(autouse=True)
def _disable_ambient_discord_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    from glassbox.eval.discord_config import DiscordConfig

    monkeypatch.setattr(
        "glassbox.eval.discord_config.load_discord_config",
        lambda *_: DiscordConfig("disabled", None, None, "missing_url"),
    )


@pytest.fixture
def discord_drift_path(tmp_path: Path) -> Path:
    from glassbox.eval.drift import create_baseline, load_policy
    from tests.eval.test_drift import AS_OF, POLICY_PATH, _seed_drift

    path = tmp_path / "drift.sqlite3"
    _seed_drift(path, recent_at=datetime.now(UTC).replace(microsecond=0) - timedelta(days=2))
    create_baseline(path, "agent-a", load_policy(POLICY_PATH),
                    supersede=False, clock=lambda: AS_OF)
    return path


@pytest.mark.parametrize("status,reason,delivery_id", [
    ("delivered", None, "delivery-one"),
    ("disabled", "missing_url", None),
    ("invalid", "invalid_url", None),
    ("skipped", "already_delivered", "delivery-one"),
    ("failed", "transport_error", "delivery-one"),
])
def test_discord_cli_delivers_exact_persisted_report_with_safe_metadata(
    discord_drift_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
    status: str, reason: str | None, delivery_id: str | None,
) -> None:  # type: ignore[no-untyped-def]
    from types import SimpleNamespace

    import glassbox.cli as cli
    from glassbox.eval.discord_config import DiscordConfig

    secret_url = "https://discord.com/api/webhooks/123/PRIVATE_TOKEN"
    config = DiscordConfig("ready", secret_url, "http://localhost:8000/drift", None)
    calls = []
    connections = []

    def load(project_root, environ):  # type: ignore[no-untyped-def]
        assert project_root == Path(cli.__file__).resolve().parents[1]
        assert environ is cli.os.environ
        with sqlite3.connect(discord_drift_path) as connection:
            assert connection.execute("SELECT count(*) FROM drift_runs").fetchone()[0] == 1
        return config

    def send(repository, report, drift_run_id, selected_config, **kwargs):  # type: ignore[no-untyped-def]
        assert selected_config is config
        assert drift_run_id == report.persisted_run_id
        assert report.status == "drift_detected"
        with sqlite3.connect(discord_drift_path) as connection:
            assert connection.execute(
                "SELECT drift_run_id FROM drift_runs"
            ).fetchone()[0] == drift_run_id
            assert connection.execute("SELECT count(*) FROM drift_results").fetchone()[0] == 4
        # The CLI owns a writable connection and must release it after delivery.
        repository._connection.execute("BEGIN IMMEDIATE")
        repository._connection.rollback()
        connections.append(repository._connection)
        calls.append(drift_run_id)
        assert callable(kwargs["clock"]) and callable(kwargs["sleep"])
        return SimpleNamespace(status=status, reason=reason, delivery_id=delivery_id,
                               webhook_url=secret_url, response_body="PRIVATE_RESPONSE")

    monkeypatch.setattr("glassbox.eval.discord_config.load_discord_config", load)
    monkeypatch.setattr("glassbox.eval.discord.deliver_drift_alert", send)

    assert cli.main(["--database", str(discord_drift_path), "drift", "--agent", "agent-a",
                     *LEGACY_DRIFT_POLICY_ARGS]) == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert calls == [payload["persisted_run_id"]]
    assert payload["discord_delivery"] == {
        "status": status, "reason": reason, "delivery_id": delivery_id,
    }
    assert "PRIVATE" not in captured.out + captured.err
    assert "http" not in captured.out + captured.err
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")


@pytest.mark.parametrize("failure_stage", ["import", "config", "open", "send", "close"])
def test_discord_cli_boundary_failure_preserves_report_and_exit_zero(
    discord_drift_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, failure_stage: str,
) -> None:  # type: ignore[no-untyped-def]
    import builtins

    from glassbox.cli import main
    from glassbox.eval.discord_config import DiscordConfig

    original_import = builtins.__import__
    original_open = Database.open
    original_close = Database.close
    boundary_started = False
    connections = []

    def fail():  # type: ignore[no-untyped-def]
        raise RuntimeError("https://discord.com/api/webhooks/123/PRIVATE_TOKEN")

    def load(*_):  # type: ignore[no-untyped-def]
        nonlocal boundary_started
        boundary_started = True
        if failure_stage == "config":
            fail()
        return DiscordConfig("disabled", None, None, "missing_url")

    def open_database(path):  # type: ignore[no-untyped-def]
        if boundary_started and failure_stage == "open":
            fail()
        database = original_open(path)
        if boundary_started:
            connections.append(database.connection)
        return database

    def send(*args, **kwargs):  # type: ignore[no-untyped-def]
        from glassbox.eval.discord import DiscordDeliveryOutcome

        if failure_stage == "send":
            fail()
        return DiscordDeliveryOutcome("disabled", "missing_url", None)

    def close(database):  # type: ignore[no-untyped-def]
        original_close(database)
        if boundary_started and failure_stage == "close":
            fail()

    def import_module(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if failure_stage == "import" and name == "glassbox.eval.discord":
            fail()
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("glassbox.eval.discord_config.load_discord_config", load)
    monkeypatch.setattr("glassbox.eval.discord.deliver_drift_alert", send)
    monkeypatch.setattr(Database, "open", open_database)
    monkeypatch.setattr(Database, "close", close)
    monkeypatch.setattr(builtins, "__import__", import_module)

    assert main(["--database", str(discord_drift_path), "drift", "--agent", "agent-a",
                 *LEGACY_DRIFT_POLICY_ARGS]) == 0

    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == "drift_detected"
    assert payload["discord_delivery"] == {
        "status": "failed", "reason": "delivery_unavailable", "delivery_id": None,
    }
    assert "PRIVATE" not in captured.out + captured.err
    with sqlite3.connect(discord_drift_path) as connection:
        assert connection.execute("SELECT drift_run_id FROM drift_runs").fetchone()[0] == (
            payload["persisted_run_id"]
        )
    for connection in connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


@pytest.mark.parametrize("status", ["healthy", "watch", "insufficient_data", "unpersisted"])
def test_discord_cli_only_loads_delivery_for_persisted_aggregate_detection(
    discord_drift_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, status: str,
) -> None:  # type: ignore[no-untyped-def]
    import builtins
    from dataclasses import replace

    from glassbox.cli import main
    from glassbox.eval.drift import run_drift_report

    original_import = builtins.__import__

    def report(*args, **kwargs):  # type: ignore[no-untyped-def]
        result = run_drift_report(*args, **kwargs)
        assert any(signal.status == "drift_detected" for signal in result.signals)
        if status == "unpersisted":
            return replace(result, persisted_run_id=None)
        return replace(result, status=status)

    def import_module(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name.startswith("glassbox.eval.discord"):
            pytest.fail("non-detected or unpersisted report imported Discord")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("glassbox.eval.drift.run_drift_report", report)
    monkeypatch.setattr(builtins, "__import__", import_module)

    assert main(["--database", str(discord_drift_path), "drift", "--agent", "agent-a",
                 *LEGACY_DRIFT_POLICY_ARGS]) == 0
    assert "discord_delivery" not in json.loads(capsys.readouterr().out)


def test_discord_cli_baseline_creation_never_imports_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:  # type: ignore[no-untyped-def]
    import builtins

    from glassbox.cli import main
    from tests.eval.test_drift import _seed_drift

    path = tmp_path / "drift.sqlite3"
    _seed_drift(path)
    original_import = builtins.__import__

    def import_module(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name.startswith("glassbox.eval.discord"):
            pytest.fail("baseline creation imported Discord")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_module)
    assert main(["--database", str(path), "drift", "baseline", "--agent", "agent-a",
                 *LEGACY_DRIFT_POLICY_ARGS, *DRIFT_WINDOW_ARGS]) == 0
    assert "discord_delivery" not in json.loads(capsys.readouterr().out)


def test_discord_imports_are_lazy_and_confined_to_report_path() -> None:
    import ast

    import glassbox.cli as cli

    tree = ast.parse(Path(cli.__file__).read_text())
    imports = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.module in {"glassbox.eval.discord", "glassbox.eval.discord_config"}
    ]
    assert {node.module for node in imports} == {
        "glassbox.eval.discord", "glassbox.eval.discord_config",
    }
    baseline_dispatch = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.If)
        and ast.unparse(node.test) == "arguments.drift_command == 'baseline'"
    )
    report_nodes = [node for branch in baseline_dispatch.orelse for node in ast.walk(branch)]
    assert all(node in report_nodes for node in imports)


@pytest.mark.parametrize("first_attempt", ["failed", "stale", "active", "delivered"])
def test_discord_cli_recovers_previous_attempt_on_separate_invocation(
    discord_drift_path, monkeypatch, capsys, first_attempt,
):
    from glassbox.cli import main
    from glassbox.eval.discord_config import DiscordConfig

    config = DiscordConfig("ready", "https://discord.com/api/webhooks/123/PRIVATE", None, None)
    monkeypatch.setattr("glassbox.eval.discord_config.load_discord_config", lambda *_: config)
    requests = []
    phase = [1]
    original_claim = Repository.claim_discord_delivery
    def claim(repository, run_id, destination_hash, *, now):
        if phase[0] == 1 and first_attempt == "stale":
            now -= timedelta(seconds=31)
        return original_claim(repository, run_id, destination_hash, now=now)
    monkeypatch.setattr(Repository, "claim_discord_delivery", claim)
    def post(url, payload, **kwargs):
        requests.append(payload)
        if phase[0] == 1:
            if first_attempt in {"stale", "active"}:
                raise RuntimeError("PRIVATE interrupted worker")
            if first_attempt == "failed":
                return 400, None
        return 204, None
    monkeypatch.setattr("glassbox.eval.discord._post_json", post)
    arguments = ["--database", str(discord_drift_path), "drift", "--agent", "agent-a",
                 *LEGACY_DRIFT_POLICY_ARGS]
    assert main(arguments) == 0
    first_output = capsys.readouterr()
    first_id = json.loads(first_output.out)["persisted_run_id"]
    first_payload = requests[0]
    phase[0] = 2
    assert main(arguments) == 0
    second_output = capsys.readouterr()
    second_id = json.loads(second_output.out)["persisted_run_id"]
    assert first_id != second_id
    expected = 2 if first_attempt in {"failed", "stale"} else 1
    assert sum(item["content"] == f"Drift run: {first_id}" for item in requests) == expected
    if expected == 2:
        assert requests[1] == first_payload  # Reuse persisted metrics and identity exactly.
    assert main(arguments) == 0
    third_output = capsys.readouterr()
    assert sum(item["content"] == f"Drift run: {first_id}" for item in requests) == expected
    assert "PRIVATE" not in str(first_output) + str(second_output) + str(third_output)
    with sqlite3.connect(discord_drift_path) as connection:
        history = connection.execute(
            "SELECT status,error_category FROM discord_deliveries WHERE drift_run_id=? "
            "ORDER BY attempt_number", (first_id,),
        ).fetchall()
    if first_attempt == "stale":
        assert history == [("failed", "stale_claim"), ("delivered", None)]
    elif first_attempt == "failed":
        assert history == [("failed", "http_4xx"), ("delivered", None)]


@pytest.mark.parametrize("position", ["parent", "baseline"])
def test_drift_baseline_policy_position_preserves_selected_policy(
    tmp_path: Path, capsys, position: str
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from glassbox.eval.drift import load_policy
    from tests.eval.test_drift import LATENCY_POLICY_TEXT, _seed_drift

    path = tmp_path / "drift.sqlite3"
    _seed_drift(path)
    policy_path = tmp_path / "latency.toml"
    policy_path.write_text(LATENCY_POLICY_TEXT.replace(
        "minimum_baseline_samples = 200", "minimum_baseline_samples = 50"
    ))
    before = ["--policy", str(policy_path)] if position == "parent" else []
    after = ["--policy", str(policy_path)] if position == "baseline" else []
    assert main([
        "--database", str(path), "drift", *before, "baseline", "--agent", "agent-a",
        *after, "--start", "2026-01-01T00:00:00Z", "--end", "2026-06-01T00:00:00Z",
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["policy_hash"] == load_policy(policy_path).policy_hash
    assert payload["baseline_window"]["start"] == "2026-01-01T00:00:00+00:00"


def _counterfactual_cli_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *,
                              remote: bool, responses: list[str | Exception],
                              count: int = 1):
    import glassbox.cli as cli
    from glassbox.eval.counterfactual_config import CounterfactualConfig
    from tests.eval.test_counterfactual import AS_OF, FakeProvider, _seed

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def]
            assert tz == UTC
            return AS_OF

    monkeypatch.setattr(cli, "datetime", FixedDatetime)

    database_path = tmp_path / "counterfactual.sqlite3"
    _seed(database_path, count=count)
    config = CounterfactualConfig(
        "openai" if remote else "ollama", "variant-model",
        "PRIVATE_CREDENTIAL" if remote else None,
        "https://api.openai.com/v1" if remote else "http://127.0.0.1:11434", remote,
    )
    provider = FakeProvider(responses)
    factories: list[object] = []
    monkeypatch.setattr(
        "glassbox.eval.counterfactual_config.load_counterfactual_config",
        lambda *_: config,
    )

    def factory(selected_config):  # type: ignore[no-untyped-def]
        factories.append(selected_config)
        return provider

    monkeypatch.setattr("glassbox.eval.counterfactual_provider.create_counterfactual_provider",
                        factory)
    return database_path, provider, factories


def _counterfactual_run_args(database_path: Path) -> list[str]:
    return [
        "--database", str(database_path), "counterfactual", "run",
        "--prompt", str(Path(__file__).parents[1] / "glassbox/eval/prompts/counterfactual_v1.md"),
        "--since", "90d",
    ]


def test_counterfactual_remote_preflight_requires_confirmation_before_provider_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_counterfactual import _answer

    path, provider, factories = _counterfactual_cli_setup(
        tmp_path, monkeypatch, remote=True, responses=[_answer()],
    )
    assert main(_counterfactual_run_args(path)) == 2
    captured = capsys.readouterr()
    assert "provider=openai" in captured.err
    assert "model=variant-model" in captured.err
    assert "base_url=https://api.openai.com/v1" in captured.err
    assert "prompt_version=counterfactual_v1" in captured.err
    assert "selected_count=1 capture_count=0" in captured.err
    assert captured.err.endswith(
        "glassbox: remote counterfactual provider requires --confirm-egress before any "
        "decision data leaves this machine; no request was sent\n"
    )
    assert captured.out == ""
    assert factories == []
    assert provider.calls == []


@pytest.mark.parametrize("settings,message", [
    ({}, "GLASSBOX_COUNTERFACTUAL_PROVIDER is required"),
    ({"GLASSBOX_COUNTERFACTUAL_PROVIDER": "PRIVATE_VALUE"},
     "unsupported counterfactual provider"),
    ({"GLASSBOX_COUNTERFACTUAL_PROVIDER": "claude"},
     "GLASSBOX_COUNTERFACTUAL_MODEL is required"),
    ({"GLASSBOX_COUNTERFACTUAL_PROVIDER": "claude",
      "GLASSBOX_COUNTERFACTUAL_MODEL": "PRIVATE_VALUE"},
     "ANTHROPIC_API_KEY is required"),
    ({"GLASSBOX_COUNTERFACTUAL_PROVIDER": "ollama",
      "GLASSBOX_COUNTERFACTUAL_MODEL": "model",
      "GLASSBOX_COUNTERFACTUAL_OLLAMA_URL": "http://user:PRIVATE_VALUE@localhost"},
     "GLASSBOX_COUNTERFACTUAL_OLLAMA_URL must be an HTTP(S) URL"),
])
def test_counterfactual_configuration_errors_name_the_setting_without_its_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
    settings: dict[str, str], message: str,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from glassbox.eval import counterfactual_config

    for key in (
        "GLASSBOX_COUNTERFACTUAL_PROVIDER", "GLASSBOX_COUNTERFACTUAL_MODEL",
        "GLASSBOX_COUNTERFACTUAL_OLLAMA_URL",
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(counterfactual_config, "dotenv_values", lambda *_, **__: {})
    database_path = tmp_path / "unused.sqlite3"

    assert main(_counterfactual_run_args(database_path)) == 2
    captured = capsys.readouterr()
    assert captured.err == f"glassbox: {message}\n"
    assert captured.out == ""
    assert not database_path.exists()


def test_counterfactual_config_reads_glassbox_root_not_caller_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from glassbox.eval import counterfactual_config
    from tests.eval.test_counterfactual import _seed

    database_path = tmp_path / "cases.sqlite3"
    _seed(database_path)
    sibling = tmp_path / "sibling-agent"
    sibling.mkdir()
    (sibling / ".env").write_text(
        "GLASSBOX_COUNTERFACTUAL_PROVIDER=ollama\n"
        "GLASSBOX_COUNTERFACTUAL_MODEL=from-sibling\n"
    )
    monkeypatch.chdir(sibling)
    for key in (
        "GLASSBOX_COUNTERFACTUAL_PROVIDER", "GLASSBOX_COUNTERFACTUAL_MODEL",
        "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    dotenv_paths: list[Path] = []

    def capture_dotenv(path: Path, **kwargs):  # type: ignore[no-untyped-def]
        dotenv_paths.append(path)
        return {}

    monkeypatch.setattr(counterfactual_config, "dotenv_values", capture_dotenv)
    assert main(_counterfactual_run_args(database_path)) == 2
    assert dotenv_paths == [Path(__file__).resolve().parents[1] / ".env"]
    assert capsys.readouterr().out == ""


def test_counterfactual_loopback_ollama_discloses_without_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_counterfactual import _answer

    path, provider, factories = _counterfactual_cli_setup(
        tmp_path, monkeypatch, remote=False, responses=[_answer()],
    )
    assert main(_counterfactual_run_args(path)) == 0
    captured = capsys.readouterr()
    assert "provider=ollama" in captured.err
    assert "model=variant-model" in captured.err
    assert "base_url=http://127.0.0.1:11434" in captured.err
    assert "prompt_version=counterfactual_v1" in captured.err
    assert "prompt_hash=" in captured.err
    assert "selected_count=1" in captured.err
    assert "capture_count=0" in captured.err
    assert "PRIVATE_CREDENTIAL" not in captured.err
    assert len(factories) == len(provider.calls) == 1
    assert json.loads(captured.out)["succeeded_count"] == 1


def test_counterfactual_run_prints_compact_json_and_zero_for_partial_case_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_counterfactual import _answer

    path, _, _ = _counterfactual_cli_setup(
        tmp_path, monkeypatch, remote=True, responses=["bad JSON", _answer()], count=2,
    )
    assert main(_counterfactual_run_args(path) + ["--confirm-egress", "--max-cases", "2"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert (payload["selected_count"], payload["succeeded_count"], payload["failed_count"]) == (
        2, 1, 1,
    )
    assert captured.out == json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
    assert "PRIVATE_CREDENTIAL" not in captured.err + captured.out
    assert "ORIGINAL_RATIONALE" not in captured.err


def test_counterfactual_run_returns_two_for_zero_successes_after_persisting_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main

    path, _, _ = _counterfactual_cli_setup(
        tmp_path, monkeypatch, remote=False, responses=["invalid response"],
    )
    assert main(_counterfactual_run_args(path)) == 2
    failed = json.loads(capsys.readouterr().out)
    assert failed["selected_count"] == 1
    assert failed["succeeded_count"] == 0
    assert failed["results"][0]["failure_code"] == "invalid_response"
    assert main(["--database", str(path), "counterfactual", "report", "--run",
                 failed["run_id"]]) == 0
    replay = json.loads(capsys.readouterr().out)
    assert replay["run_id"] == failed["run_id"]
    assert replay["results"][0]["failure_code"] == "invalid_response"


def test_counterfactual_run_returns_two_for_empty_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main

    path, _, factories = _counterfactual_cli_setup(
        tmp_path, monkeypatch, remote=False, responses=[],
    )
    assert main(_counterfactual_run_args(path)[:-1] + ["1d"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["selected_count"] == 0
    assert payload["results"] == []
    assert factories == []


@pytest.mark.parametrize("execution_mode", ["offline", "live_shadow"])
def test_counterfactual_report_exposes_saved_execution_mode(
    tmp_path: Path, capsys, execution_mode: str,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_counterfactual import FakeProvider, _answer, _execute, _seed

    path = tmp_path / "cases.sqlite3"
    _seed(path)
    original, detail = _execute(
        path, FakeProvider([_answer()]), execution_mode=execution_mode,
        enrich_outcomes=execution_mode == "offline",
    )
    assert detail.run.execution_mode == execution_mode
    assert main(["--database", str(path), "counterfactual", "report", "--run",
                 original.run_id]) == 0
    assert json.loads(capsys.readouterr().out)["execution_mode"] == execution_mode


def test_counterfactual_report_replays_original_maturity_status(
    tmp_path: Path, capsys,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_counterfactual import (
        DECIDED,
        FakeProvider,
        _answer,
        _execute,
        _seed,
    )

    path = tmp_path / "cases.sqlite3"
    _seed(path, outcome=True)
    original, _ = _execute(
        path, FakeProvider([_answer()]), as_of=DECIDED + timedelta(days=2)
    )
    assert main(["--database", str(path), "counterfactual", "report", "--run",
                 original.run_id]) == 0
    assert json.loads(capsys.readouterr().out) == original.to_dict()


def test_counterfactual_report_returns_two_for_unknown_run_and_never_writes(
    tmp_path: Path, capsys,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main

    path = tmp_path / "counterfactual.sqlite3"
    database = Database.open(path)
    database.close()
    before = path.read_bytes()
    assert main(["--database", str(path), "counterfactual", "report", "--run",
                 "01ARZ3NDEKTSV4RRFFQ69G5FAZ"]) == 2
    assert capsys.readouterr().err == "glassbox: unable to run counterfactual command\n"
    assert path.read_bytes() == before


def test_counterfactual_preflight_and_run_share_as_of_filter_before_case_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:  # type: ignore[no-untyped-def]
    import glassbox.cli as cli
    from tests.eval.test_counterfactual import DECIDED, DECISION_IDS, _answer

    path, provider, _ = _counterfactual_cli_setup(
        tmp_path, monkeypatch, remote=False, responses=[_answer()], count=2,
    )

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def]
            assert tz == UTC
            return DECIDED + timedelta(seconds=30)

    monkeypatch.setattr(cli, "datetime", FixedDatetime)
    assert cli.main(_counterfactual_run_args(path) + ["--max-cases", "1"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "selected_count=1" in captured.err
    assert payload["as_of"] == "2026-08-01T12:00:30Z"
    assert [item["decision_id"] for item in payload["results"]] == [DECISION_IDS[0]]
    assert len(provider.calls) == 1


@pytest.mark.parametrize("subcommand", ["run", "report"])
def test_counterfactual_import_failure_is_one_safe_error_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, subcommand: str,
) -> None:  # type: ignore[no-untyped-def]
    import builtins

    from glassbox.cli import main

    real_import = builtins.__import__

    def missing_optional(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name == "glassbox.eval.counterfactual":
            raise ModuleNotFoundError("secret path and credential must not be printed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", missing_optional)
    path = tmp_path / "private.sqlite3"
    args = (_counterfactual_run_args(path) if subcommand == "run" else [
        "--database", str(path), "counterfactual", "report", "--run",
        "01ARZ3NDEKTSV4RRFFQ69G5FAZ",
    ])
    assert main(args) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to run counterfactual command\n"


def test_counterfactual_disclosed_selection_is_frozen_against_backdated_insert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:  # type: ignore[no-untyped-def]
    import glassbox.cli as cli
    import glassbox.eval.counterfactual as counterfactual
    from tests.eval.test_counterfactual import DECIDED, DECISION_IDS, TRACE_ID, _answer

    path, provider, _ = _counterfactual_cli_setup(
        tmp_path, monkeypatch, remote=False, responses=[_answer()],
    )

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def]
            assert tz == UTC
            return DECIDED + timedelta(seconds=30)

    monkeypatch.setattr(cli, "datetime", FixedDatetime)
    original_run = counterfactual.run_counterfactual

    def insert_then_run(*args, **kwargs):  # type: ignore[no-untyped-def]
        database = Database.open(path)
        try:
            Repository(database).write_event(DecisionEvent(
                decision_id="01ARZ3NDEKTSV4RRFFQ69G5FA9", trace_id=TRACE_ID,
                agent_name="replenishment-triage", agent_version="source-v1",
                entity_type="sku_dc", entity_id="inserted-after-disclosure",
                decision_type="triage", recommendation={"urgency": "LOW"},
                rationale="newly inserted", rationale_citations=(), confidence=0.71,
                alternatives_considered=({"action": "wait"},),
                decided_at=DECIDED + timedelta(seconds=20),
            ))
        finally:
            database.close()
        return original_run(*args, **kwargs)

    monkeypatch.setattr(counterfactual, "run_counterfactual", insert_then_run)
    assert cli.main(_counterfactual_run_args(path) + ["--max-cases", "1"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "selected_count=1" in captured.err
    assert [result["decision_id"] for result in payload["results"]] == [DECISION_IDS[0]]
    assert len(provider.calls) == 1
    assert "inserted-after-disclosure" not in provider.calls[0][1]


@pytest.mark.parametrize("defect", ["prompt", "policy", "database"])
def test_counterfactual_bad_local_inputs_have_one_safe_error_line_before_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, defect: str,
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_counterfactual import _answer

    path, _, factories = _counterfactual_cli_setup(
        tmp_path, monkeypatch, remote=False, responses=[_answer()],
    )
    args = _counterfactual_run_args(path)
    private_path = tmp_path / "PRIVATE_PATH"
    if defect == "prompt":
        args[args.index("--prompt") + 1] = str(private_path)
    elif defect == "policy":
        args.extend(["--outcome-policy", str(private_path)])
    else:
        args[args.index("--database") + 1] = str(private_path)
    assert main(args) == 2
    captured = capsys.readouterr()
    assert captured.err == "glassbox: unable to run counterfactual command\n"
    assert captured.out == ""
    assert factories == []


@pytest.mark.parametrize("start,end", [
    ("2026-01-01T00:00:00+00:00", "2026-06-01T00:00:00Z"),
    ("2026-06-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    ("2026-01-01T00:00:00Z", "9999-06-01T00:00:00Z"),
])
def test_drift_baseline_rejects_invalid_window_before_writing(
    tmp_path: Path, capsys, start: str, end: str
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    path = tmp_path / "sensitive.sqlite3"
    database = Database.open(path)
    database.close()
    assert main(["--database", str(path), "drift", "baseline", "--agent", "agent-a",
                 "--start", start, "--end", end]) == 2
    captured = capsys.readouterr()
    assert str(path) not in captured.err
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM drift_baselines").fetchone()[0] == 0


def test_drift_baseline_warns_on_recent_overlap_and_persists_window(
    tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_drift import _seed_drift
    end = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)
    start = end - timedelta(days=2)
    path = tmp_path / "drift.sqlite3"
    _seed_drift(path, baseline_decisions=500, recent_at=start + timedelta(hours=1))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE decisions SET decided_at = ?",
            ((start + timedelta(hours=1)).isoformat().replace("+00:00", "Z"),),
        )
    start_text, end_text = [value.isoformat().replace("+00:00", "Z") for value in (start, end)]
    assert main(["--database", str(path), "drift", "baseline", "--agent", "agent-a",
                 "--start", start_text, "--end", end_text]) == 0
    captured = capsys.readouterr()
    assert "overlaps the recent window" in captured.err
    assert json.loads(captured.out)["baseline_window"]["end"] == end.isoformat()


def test_outcomes_import_missing_database_does_not_create_it(
    tmp_path: Path, capsys, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import json_row
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("GLASSBOX_DATABASE", raising=False)
    input_path = tmp_path / "input.jsonl"
    input_path.write_text(json_row())
    assert main(["outcomes", "import", "--input", str(input_path),
                 "--rejects", str(tmp_path / "rejects.jsonl")]) == 2
    assert not (tmp_path / "glassbox.sqlite3").exists()
    assert capsys.readouterr().err == "glassbox: unable to run outcomes command\n"


def test_drift_deficient_baseline_names_signal_without_database_path(
    tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_drift import LATENCY_POLICY_TEXT, _seed_drift
    path = tmp_path / "private.sqlite3"
    _seed_drift(path)
    policy = tmp_path / "latency.toml"
    policy.write_text(LATENCY_POLICY_TEXT)
    assert main(["--database", str(path), "drift", "baseline", "--agent", "agent-a",
                 "--policy", str(policy), "--start", "2026-01-01T00:00:00Z",
                 "--end", "2026-06-01T00:00:00Z"]) == 2
    captured = capsys.readouterr()
    assert "trace_latency_ms" in captured.err
    assert str(path) not in captured.err


@pytest.mark.parametrize("command", ["report", "baseline"])
def test_drift_calendar_overflow_returns_safe_operational_failure(
    tmp_path: Path, capsys, command: str
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_drift import LATENCY_POLICY_TEXT, _seed_drift

    path = tmp_path / "private.sqlite3"
    _seed_drift(path)
    policy = tmp_path / "oversized-duration.toml"
    policy.write_text(LATENCY_POLICY_TEXT.replace('"7d"', '"999999999d"'))
    operation = ["baseline"] if command == "baseline" else []
    window = DRIFT_WINDOW_ARGS if command == "baseline" else []
    assert main([
        "--database", str(path), "drift", *operation, "--agent", "agent-a",
        "--policy", str(policy), *window,
    ]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to run drift command\n"
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM drift_baselines").fetchone()[0] == 0
        assert connection.execute("SELECT count(*) FROM drift_runs").fetchone()[0] == 0


def test_outcomes_default_policy_imports_high_urgency_as_true_positive(
    tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import json_row, seed_outcomes_database

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    with sqlite3.connect(path) as connection:
        connection.execute('UPDATE decisions SET recommendation = ?',
                           (json.dumps({"urgency": "HIGH", "action": "Review now"}),))
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n")
    assert main(["--database", str(path), "outcomes", "import", "--input", str(input_path),
                 "--rejects", str(rejects)]) == 0
    capsys.readouterr()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT label FROM outcomes").fetchone() == ("tp",)


def test_outcomes_import_returns_one_and_writes_rejects_for_partial_success(
    tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import json_row, seed_outcomes_database

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n" + json_row(value={"occurred": False}) + "\n")
    assert main([
        "--database", str(path), "outcomes", "import",
        "--policy", "glassbox/eval/policies/reconciliation_v1.toml",
        "--input", str(input_path), "--rejects", str(rejects),
    ]) == 1
    captured = capsys.readouterr()
    assert captured.out == '{"accepted":1,"rejected":1,"replayed":0}\n'
    assert captured.err == ""
    assert json.loads(rejects.read_text()) == {
        "line": 2, "source_id": "stockout-1", "reason": "source_id_conflict",
    }
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 1


def test_outcomes_import_returns_zero_for_clean_idempotent_replay(
    tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import json_row, seed_outcomes_database

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n")
    args = [
        "--database", str(path), "outcomes", "import",
        "--policy", "glassbox/eval/policies/reconciliation_v1.toml",
        "--input", str(input_path), "--rejects", str(rejects),
    ]
    assert main(args) == 0
    capsys.readouterr()
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out) == {"accepted": 0, "replayed": 1, "rejected": 0}
    assert rejects.read_bytes() == b""


@pytest.mark.parametrize("horizon", [2**63, 10**100])
def test_outcomes_import_horizon_overflow_has_defined_exit_and_safe_json(
    tmp_path: Path, capsys, horizon: int
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import json_row, seed_outcomes_database

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row(horizon_days=horizon) + "\n")
    assert main([
        "--database", str(path), "outcomes", "import",
        "--policy", "glassbox/eval/policies/reconciliation_v1.toml",
        "--input", str(input_path), "--rejects", str(rejects),
    ]) == 1
    captured = capsys.readouterr()
    assert captured.out == '{"accepted":0,"rejected":1,"replayed":0}\n'
    assert captured.err == ""
    assert json.loads(rejects.read_text()) == {
        "line": 1, "source_id": "stockout-1", "reason": "invalid_shape",
    }
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 0


def test_outcomes_import_rejects_submicrosecond_lines_and_keeps_later_valid_line(
    tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import json_row, seed_outcomes_database

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text("\n".join([
        json_row(observed_at="2026-10-04T00:00:00.1234561Z"),
        json_row(observed_at="2026-10-04T00:00:00.1234562Z"),
        json_row(observed_at="2026-10-04T00:00:00.123456Z"),
    ]) + "\n")

    assert main([
        "--database", str(path), "outcomes", "import",
        "--policy", "glassbox/eval/policies/reconciliation_v1.toml",
        "--input", str(input_path), "--rejects", str(rejects),
    ]) == 1

    captured = capsys.readouterr()
    assert captured.out == '{"accepted":1,"rejected":2,"replayed":0}\n'
    assert captured.err == ""
    assert [json.loads(line) for line in rejects.read_text().splitlines()] == [
        {"line": number, "source_id": "stockout-1", "reason": "invalid_timestamp"}
        for number in (1, 2)
    ]
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT observed_at FROM outcomes").fetchall() == [
            ("2026-10-04T00:00:00.123456Z",)
        ]


@pytest.mark.parametrize(
    "changes",
    [
        {"source_id": "\ud800"},
        {"outcome_type": "stockout_\udfff"},
        {"value": {"occurred": True, "notes": "\ud800"}},
        {"value": {"occurred": True, "\udfff": "private"}},
        {"value": {"occurred": True, "nested": ["\ud800"]}},
    ],
)
def test_outcomes_import_rejects_lone_surrogates_and_keeps_later_valid_line(
    tmp_path: Path, capsys, changes
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import json_row, seed_outcomes_database

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    valid_value = {"occurred": True, "notes": "\U0001f600"}
    input_path.write_text(json_row(**changes) + "\n" + json_row(value=valid_value) + "\n")

    assert main([
        "--database", str(path), "outcomes", "import",
        "--policy", "glassbox/eval/policies/reconciliation_v1.toml",
        "--input", str(input_path), "--rejects", str(rejects),
    ]) == 1

    captured = capsys.readouterr()
    assert captured.out == '{"accepted":1,"rejected":1,"replayed":0}\n'
    assert captured.err == ""
    assert json.loads(rejects.read_text()) == {
        "line": 1, "source_id": None if "source_id" in changes else "stockout-1",
        "reason": "invalid_shape",
    }
    with sqlite3.connect(path) as connection:
        assert [json.loads(row[0]) for row in connection.execute("SELECT value FROM outcomes")] == (
            [valid_value]
        )


def test_outcomes_import_rejects_duplicate_decision_policy_before_creating_database(
    tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import POLICY, json_row

    policy_path = tmp_path / "ambiguous.toml"
    policy_path.write_text(POLICY + POLICY[POLICY.index("[[rules]]"):].replace(
        'outcome_type = "stockout_occurred"', 'outcome_type = "delivery_occurred"'
    ))
    path = tmp_path / "missing.sqlite3"
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n")

    assert main([
        "--database", str(path), "outcomes", "import", "--policy", str(policy_path),
        "--input", str(input_path), "--rejects", str(rejects),
    ]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to run outcomes command\n"
    assert not path.exists()
    assert not rejects.exists()
    assert not rejects.with_name(".rejects.jsonl.tmp").exists()


@pytest.mark.parametrize("failure", ["policy", "input", "rejects", "database"])
def test_outcomes_commands_return_two_for_invalid_policy_or_io(
    tmp_path: Path, capsys, failure: str
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import json_row, seed_outcomes_database

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n")
    args = ["--database", str(path), "outcomes", "import"]
    if failure == "policy":
        invalid = tmp_path / "invalid.toml"
        invalid.write_text("private-invalid-policy")
        args.extend(["--policy", str(invalid)])
    elif failure == "input":
        input_path = tmp_path / "absent.jsonl"
    elif failure == "rejects":
        rejects.mkdir()
    else:
        path.write_bytes(b"private-invalid-database")
    args.extend(["--input", str(input_path), "--rejects", str(rejects)])
    assert main(args) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to run outcomes command\n"
    if failure != "database":
        with sqlite3.connect(path) as connection:
            assert connection.execute("SELECT count(*) FROM outcomes").fetchone()[0] == 0


def test_outcomes_import_looped_temporary_symlink_returns_safe_operational_exit(
    tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_reconciliation import json_row, seed_outcomes_database

    path = tmp_path / "glassbox.sqlite3"
    seed_outcomes_database(path)
    before = path.read_bytes()
    input_path, rejects = tmp_path / "input.jsonl", tmp_path / "rejects.jsonl"
    input_path.write_text(json_row() + "\n")
    rejects.write_text("old complete artifact")
    temporary = tmp_path / ".rejects.jsonl.tmp"
    temporary.symlink_to(temporary.name)

    assert main([
        "--database", str(path), "outcomes", "import",
        "--input", str(input_path), "--rejects", str(rejects),
    ]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to run outcomes command\n"
    assert path.read_bytes() == before
    assert rejects.read_text() == "old complete artifact"
    assert temporary.is_symlink()
    assert temporary.readlink() == Path(temporary.name)


def test_outcomes_report_prints_policy_provenance_and_null_metrics(
    tmp_path: Path, capsys
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from glassbox.eval.reconciliation import default_policy_path, load_policy

    path = tmp_path / "glassbox.sqlite3"
    Database.open(path).close()
    before = path.read_bytes()
    policy = load_policy(default_policy_path())
    assert main(["--database", str(path), "outcomes", "report"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["policy_version"] == policy.policy_version
    assert payload["policy_hash"] == policy.policy_hash
    assert payload["totals"]["mature"] == payload["totals"]["labelled"] == 0
    for metric in ("coverage", "precision", "recall", "override_rate"):
        assert payload["totals"][metric] is None
    assert path.read_bytes() == before


def test_outcomes_imports_stay_inside_outcomes_dispatch_branch() -> None:
    import ast

    import glassbox.cli

    tree = ast.parse(Path(glassbox.cli.__file__).read_text())
    imports = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module == "glassbox.eval.reconciliation"
    ]
    assert imports
    dispatch = next(
        node for node in ast.walk(tree)
        if isinstance(node, ast.If)
        and ast.unparse(node.test) == "arguments.command == 'outcomes'"
    )
    assert all(node in list(ast.walk(dispatch)) for node in imports)


def test_drift_cli_detected_status_is_json_and_exit_zero(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from glassbox.eval.drift import create_baseline, load_policy
    from tests.eval.test_drift import AS_OF, _seed_drift

    path = tmp_path / "drift.sqlite3"
    _seed_drift(path, recent_at=datetime.now(UTC).replace(microsecond=0) - timedelta(days=2))
    policy = load_policy(
        Path(__file__).resolve().parent.parent / "glassbox/eval/policies/drift_v1.toml"
    )
    create_baseline(path, "agent-a", policy, supersede=False, clock=lambda: AS_OF)
    assert main([
        "--database", str(path), "drift", "--agent", "agent-a", *LEGACY_DRIFT_POLICY_ARGS
    ]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "drift_detected"
    assert payload["policy_hash"] == policy.policy_hash
    assert payload["monitored_signals"] == [signal.name for signal in policy.signals]


def test_drift_cli_baseline_and_operational_exits(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_drift import _seed_drift

    missing = tmp_path / "missing.sqlite3"
    assert main(["--database", str(missing), "drift", "--agent", "agent-a"]) == 2
    assert "unable to run drift command" in capsys.readouterr().err
    path = tmp_path / "drift.sqlite3"
    _seed_drift(path, recent_at=datetime.now(UTC).replace(microsecond=0) - timedelta(days=2))
    baseline_args = [
        "--database", str(path), "drift", "baseline", "--agent", "agent-a",
        *LEGACY_DRIFT_POLICY_ARGS, *DRIFT_WINDOW_ARGS,
    ]
    assert main(baseline_args) == 0
    assert main(baseline_args) == 2
    assert main(baseline_args + ["--supersede-baseline"]) == 0
    assert "unable to run drift command" in capsys.readouterr().err


def test_drift_cli_insufficient_baseline_exits_two(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_drift import _seed_drift

    path = tmp_path / "drift.sqlite3"
    _seed_drift(path, baseline_decisions=99)
    assert main([
        "--database", str(path), "drift", "baseline", "--agent", "agent-a",
        *LEGACY_DRIFT_POLICY_ARGS, *DRIFT_WINDOW_ARGS,
    ]) == 2
    assert capsys.readouterr().err.strip() == (
        "glassbox: confidence baseline has 99 samples; requires 100"
    )


def test_drift_cli_malformed_baseline_exits_two(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_drift import _seed_drift

    path = tmp_path / "drift.sqlite3"
    _seed_drift(path)
    assert main([
        "--database", str(path), "drift", "baseline", "--agent", "agent-a",
        *LEGACY_DRIFT_POLICY_ARGS, *DRIFT_WINDOW_ARGS,
    ]) == 0
    capsys.readouterr()
    database = Database.open(path)
    try:
        database.connection.execute("UPDATE drift_baselines SET reference_json = '{}' ")
        database.connection.commit()
    finally:
        database.close()
    assert main([
        "--database", str(path), "drift", "--agent", "agent-a", *LEGACY_DRIFT_POLICY_ARGS
    ]) == 2
    assert capsys.readouterr().err.strip() == "glassbox: unable to run drift command"


@pytest.mark.parametrize(
    "malformation",
    (
        "empty_histogram_counts",
        "histogram_dimensions",
        "negative_histogram_count",
        "nonfinite_trace_mean",
        "overflow_trace_mean",
        "trace_count_semantics",
        "reference_not_mapping",
        "versions_not_mapping",
        "negative_version_count",
        "invalid_decisions_per_trace",
    ),
)
def test_drift_malformed_saved_material_is_policy_error_and_cli_exit_two(
    tmp_path: Path, capsys, malformation: str
) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from glassbox.eval.drift import DriftPolicyError, load_policy, run_drift_report
    from tests.eval.test_drift import AS_OF, POLICY_PATH, _seed_drift

    path = tmp_path / "drift.sqlite3"
    _seed_drift(path)
    assert main([
        "--database", str(path), "drift", "baseline", "--agent", "agent-a",
        *LEGACY_DRIFT_POLICY_ARGS, *DRIFT_WINDOW_ARGS,
    ]) == 0
    capsys.readouterr()
    database = Database.open(path)
    try:
        connection = database.connection
        reference = json.loads(
            connection.execute("SELECT reference_json FROM drift_baselines").fetchone()[0]
        )
        versions = json.loads(
            connection.execute("SELECT version_counts_json FROM drift_baselines").fetchone()[0]
        )
        if malformation == "empty_histogram_counts":
            reference["confidence"]["counts"] = []
        elif malformation == "histogram_dimensions":
            reference["confidence"]["labels"] = []
        elif malformation == "negative_histogram_count":
            reference["confidence"]["counts"][0] = -1
        elif malformation == "nonfinite_trace_mean":
            reference["trace_latency_ms"]["mean"] = "nan"
        elif malformation == "overflow_trace_mean":
            reference["trace_latency_ms"]["mean"] = 10**1000
        elif malformation == "trace_count_semantics":
            reference["trace_latency_ms"]["count"] = 0
        elif malformation == "reference_not_mapping":
            reference["confidence"] = []
        elif malformation == "versions_not_mapping":
            versions["versions"] = []
        elif malformation == "negative_version_count":
            versions["versions"]["v1"]["traces"] = -1
        else:
            versions["decisions_per_trace"] = -1
        connection.execute(
            "UPDATE drift_baselines SET reference_json = ?, version_counts_json = ?",
            (json.dumps(reference), json.dumps(versions)),
        )
        connection.commit()
    finally:
        database.close()

    with pytest.raises(DriftPolicyError, match="stored drift baseline"):
        run_drift_report(
            path, "agent-a", load_policy(POLICY_PATH), clock=lambda: AS_OF, persist=False
        )
    assert main([
        "--database", str(path), "drift", "--agent", "agent-a", *LEGACY_DRIFT_POLICY_ARGS
    ]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == "glassbox: unable to run drift command"


def test_drift_cli_policy_override_and_insufficient_baseline(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    from glassbox.cli import main
    from tests.eval.test_drift import POLICY_PATH, _seed_drift

    path = tmp_path / "drift.sqlite3"
    _seed_drift(path, recent_at=datetime.now(UTC).replace(microsecond=0) - timedelta(days=2))
    assert main(["--database", str(path), "drift", "--agent", "agent-a"]) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "baseline_not_created"
    custom = tmp_path / "custom.toml"
    custom.write_text(
        POLICY_PATH.read_text().replace("warning_threshold = 0.10", "warning_threshold = 0.11")
    )
    args = [
        "--database",
        str(path),
        "drift",
        "baseline",
        "--agent",
        "agent-a",
        "--policy",
        str(custom),
        *DRIFT_WINDOW_ARGS,
    ]
    assert main(args) == 0
    capsys.readouterr()
    assert main(["--database", str(path), "drift", "--agent", "agent-a"]) == 0
    assert json.loads(capsys.readouterr().out)["reason"] == "policy_changed_requires_rebaseline"
    assert (
        main(["--database", str(path), "drift", "--agent", "agent-a", "--policy", str(custom)]) == 0
    )
    assert json.loads(capsys.readouterr().out)["status"] == "drift_detected"


def _repository_with_trace(path: Path) -> Database:
    database = Database.open(path)
    repository = Repository(database)
    repository.write_event(
        TraceEvent(
            trace_id=TRACE_ID,
            agent_name="replenishment-triage",
            agent_version="test",
            started_at=TIMESTAMP,
            ended_at=TIMESTAMP,
            environment="dev",
        )
    )
    repository.write_event(
        SpanEvent(
            span_id=SPAN_ID,
            trace_id=TRACE_ID,
            name="triage.run",
            span_kind="compute",
            started_at=TIMESTAMP,
            ended_at=TIMESTAMP,
        )
    )
    repository.write_event(
        DecisionEvent(
            decision_id=DECISION_ID,
            trace_id=TRACE_ID,
            agent_name="replenishment-triage",
            agent_version="test",
            entity_type="exception",
            entity_id="EXC-REDACTED",
            decision_type="triage",
            recommendation={"action": "review"},
            rationale="A redacted test decision.",
            rationale_citations=("inventory",),
            confidence=0.8,
            alternatives_considered=(),
            decided_at=TIMESTAMP,
        )
    )
    repository.write_event(
        EvidenceEvent(
            evidence_id="inventory",
            decision_id=DECISION_ID,
            source_system="sample",
            source_ref="redacted",
            field_name="on_hand",
            field_value=0,
            weight=0.8,
            retrieved_at=TIMESTAMP,
        )
    )
    return database


def test_trace_command_emits_a_stable_trace_tree_json(tmp_path: Path, capsys) -> None:
    from glassbox.cli import main

    database_path = tmp_path / "glassbox.sqlite3"
    database = _repository_with_trace(database_path)
    database.close()

    assert main(["--database", str(database_path), "trace", TRACE_ID]) == 0

    first_output = capsys.readouterr().out
    assert main(["--database", str(database_path), "trace", TRACE_ID]) == 0
    second_output = capsys.readouterr().out

    assert first_output == second_output
    assert json.loads(first_output) == {
        "decisions": [
            {
                "decision": {
                    "agent_name": "replenishment-triage",
                    "agent_version": "test",
                    "alternatives_considered": [],
                    "confidence": 0.8,
                    "decided_at": "2026-08-22T14:30:45Z",
                    "decision_id": DECISION_ID,
                    "decision_type": "triage",
                    "entity_id": "EXC-REDACTED",
                    "entity_type": "exception",
                    "rationale": "A redacted test decision.",
                    "rationale_citations": ["inventory"],
                    "recommendation": {"action": "review"},
                    "trace_id": TRACE_ID,
                },
                "evidence": [
                    {
                        "decision_id": DECISION_ID,
                        "evidence_id": "inventory",
                        "field_name": "on_hand",
                        "field_value": 0,
                        "retrieved_at": "2026-08-22T14:30:45Z",
                        "source_ref": "redacted",
                        "source_system": "sample",
                        "weight": 0.8,
                    }
                ],
            }
        ],
        "spans": [
            {
                "ended_at": "2026-08-22T14:30:45Z",
                "attributes": {},
                "name": "triage.run",
                "span_id": SPAN_ID,
                "span_kind": "compute",
                "started_at": "2026-08-22T14:30:45Z",
                "trace_id": TRACE_ID,
            }
        ],
        "trace": {
            "agent_name": "replenishment-triage",
            "agent_version": "test",
            "attributes": {},
            "ended_at": "2026-08-22T14:30:45Z",
            "environment": "dev",
            "started_at": "2026-08-22T14:30:45Z",
            "status": "ok",
            "trace_id": TRACE_ID,
        },
    }


def test_trace_command_reads_committed_data_while_the_writer_connection_is_open(
    tmp_path: Path, capsys
) -> None:
    """A trace is fully committed as soon as write_event() returns, but in WAL
    mode that commit can still be sitting only in the -wal file until the last
    connection closes or an auto-checkpoint fires. The CLI must see it anyway --
    that's the normal case of inspecting a trace from a still-running agent."""
    from glassbox.cli import main

    database_path = tmp_path / "glassbox.sqlite3"
    database = _repository_with_trace(database_path)
    try:
        assert main(["--database", str(database_path), "trace", TRACE_ID]) == 0
    finally:
        database.close()

    output = capsys.readouterr().out
    assert json.loads(output)["trace"]["trace_id"] == TRACE_ID


def test_trace_command_never_mutates_the_database(tmp_path: Path, capsys) -> None:
    """Reading a WAL-mode database inherently needs a wal-index for any reader,
    creating -wal/-shm sidecar files even for a read-only connection -- that is
    expected and is what makes reading live, uncheckpointed data possible. What
    must never happen is a mutation of the stored records."""
    import sqlite3

    from glassbox.cli import main

    database_path = tmp_path / "glassbox.sqlite3"
    database = _repository_with_trace(database_path)
    database.close()
    inspection = sqlite3.connect(database_path)
    rows_before = inspection.execute("SELECT * FROM traces").fetchall()
    inspection.close()

    assert main(["--database", str(database_path), "trace", TRACE_ID]) == 0
    capsys.readouterr()

    inspection = sqlite3.connect(database_path)
    rows_after = inspection.execute("SELECT * FROM traces").fetchall()
    inspection.close()
    assert rows_after == rows_before


def test_dashboard_command_writes_one_read_only_snapshot(tmp_path: Path, capsys) -> None:
    from glassbox.cli import main

    path = tmp_path / "glassbox.sqlite3"
    database = _repository_with_trace(path)
    before = list(database.connection.iterdump())
    database.close()
    output = tmp_path / "dashboard.html"

    assert main(["--database", str(path), "dashboard", "--output", str(output)]) == 0

    assert output.is_file()
    assert "Static operations dashboard" in output.read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""
    database = Database.open_read_only(path)
    try:
        assert list(database.connection.iterdump()) == before
    finally:
        database.close()


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
@pytest.mark.parametrize("alias", [
    "direct", "relative", "directory_symlink", "output_symlink", "source_symlink", "hardlink",
])
def test_dashboard_command_rejects_database_and_sidecar_output_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, suffix: str, alias: str,
) -> None:
    from glassbox import dashboard
    from glassbox.cli import main

    path = tmp_path / "glassbox.sqlite3"
    Database.open(path).close()
    target = Path(str(path) + suffix)
    if suffix:
        target.write_bytes(b"PRIVATE SQLite sidecar")
    original_source = path.read_bytes()
    original_target = target.read_bytes()
    output = target
    if alias == "relative":
        monkeypatch.chdir(tmp_path)
        output = Path(target.name)
    elif alias == "directory_symlink":
        directory = tmp_path / "alias"
        directory.symlink_to(tmp_path, target_is_directory=True)
        output = directory / target.name
    elif alias == "output_symlink":
        output = tmp_path / "output.html"
        output.symlink_to(target)
    elif alias == "source_symlink":
        source_alias = tmp_path / "source.sqlite3"
        source_alias.symlink_to(path)
        path = source_alias
    elif alias == "hardlink":
        output = tmp_path / "output.html"
        output.hardlink_to(target)

    def forbidden(*args, **kwargs):  # type: ignore[no-untyped-def]
        pytest.fail("protected output reached the dashboard generation pipeline")

    monkeypatch.setattr(dashboard, "build_dashboard", forbidden)
    monkeypatch.setattr(dashboard, "write_dashboard", forbidden)

    assert main([
        "--database", str(path), "dashboard", "--output", str(output), "--overwrite",
    ]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to generate dashboard\n"
    assert path.read_bytes() == original_source
    assert target.read_bytes() == original_target


@pytest.mark.parametrize("location", ["output", "source", "-wal", "-shm", "-journal"])
def test_dashboard_command_rejects_symlink_loops_before_database_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, location: str,
) -> None:
    from glassbox import dashboard
    from glassbox.cli import main

    original_path = tmp_path / "glassbox.sqlite3"
    Database.open(original_path).close()
    original_bytes = original_path.read_bytes()
    path = original_path
    output = tmp_path / "PRIVATE-dashboard.html"
    if location == "output":
        cyclic_path = output
    elif location == "source":
        path = tmp_path / "PRIVATE-source.sqlite3"
        cyclic_path = path
    else:
        cyclic_path = Path(str(path) + location)
    cyclic_path.symlink_to(cyclic_path.name)

    def forbidden(*args, **kwargs):  # type: ignore[no-untyped-def]
        pytest.fail("cyclic path reached database access or dashboard generation")

    monkeypatch.setattr(Database, "open_read_only", forbidden)
    monkeypatch.setattr(dashboard, "build_dashboard", forbidden)
    monkeypatch.setattr(dashboard, "write_dashboard", forbidden)

    assert main([
        "--database", str(path), "dashboard", "--output", str(output), "--overwrite",
    ]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to generate dashboard\n"
    assert original_path.read_bytes() == original_bytes
    assert cyclic_path.is_symlink()
    assert cyclic_path.readlink() == Path(cyclic_path.name)
    if location != "output":
        assert not output.exists()


def test_dashboard_command_missing_database_has_one_generic_error(tmp_path: Path, capsys) -> None:
    from glassbox.cli import main

    path = tmp_path / "PRIVATE-missing.sqlite3"
    output = tmp_path / "dashboard.html"

    assert main(["--database", str(path), "dashboard", "--output", str(output)]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to generate dashboard\n"
    assert not path.exists()
    assert not output.exists()


def test_dashboard_command_preserves_existing_output_without_overwrite(
    tmp_path: Path, capsys,
) -> None:
    from glassbox.cli import main

    path = tmp_path / "glassbox.sqlite3"
    _repository_with_trace(path).close()
    output = tmp_path / "dashboard.html"
    original = b"PRIVATE original artifact\x00\xff"
    output.write_bytes(original)
    arguments = ["--database", str(path), "dashboard", "--output", str(output)]

    assert main(arguments) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to generate dashboard\n"
    assert output.read_bytes() == original

    assert main([*arguments, "--overwrite"]) == 0
    assert "Static operations dashboard" in output.read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


@pytest.mark.parametrize("failure_type", [
    "DashboardError", "ReadOnlyDatabaseError", "OSError", "sqlite3.Error", "ValueError",
])
@pytest.mark.parametrize("stage", ["build_dashboard", "render_dashboard", "write_dashboard"])
def test_dashboard_command_operational_errors_are_generic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, failure_type: str, stage: str,
) -> None:
    from glassbox import dashboard
    from glassbox.cli import main
    from glassbox.store import ReadOnlyDatabaseError

    failures = {
        "DashboardError": dashboard.DashboardError,
        "ReadOnlyDatabaseError": ReadOnlyDatabaseError,
        "OSError": OSError,
        "sqlite3.Error": sqlite3.Error,
        "ValueError": ValueError,
    }
    path = tmp_path / "glassbox.sqlite3"
    Database.open(path).close()
    output = tmp_path / "dashboard.html"

    def fail(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise failures[failure_type]("PRIVATE path, credential, SQLite detail")

    monkeypatch.setattr(dashboard, stage, fail)

    assert main(["--database", str(path), "dashboard", "--output", str(output)]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to generate dashboard\n"
    assert not output.exists()


@pytest.mark.parametrize("template", [None, "{{", "{{ PRIVATE_MISSING.name }}"])
def test_dashboard_command_normalizes_template_failures_and_preserves_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, template: str | None,
) -> None:
    from jinja2 import DictLoader, Environment

    from glassbox import dashboard
    from glassbox.cli import main

    path = tmp_path / "glassbox.sqlite3"
    Database.open(path).close()
    output = tmp_path / "dashboard.html"
    original = b"PRIVATE original artifact"
    output.write_bytes(original)
    templates = {} if template is None else {"dashboard.html": template}
    monkeypatch.setattr(dashboard, "_TEMPLATES", Environment(loader=DictLoader(templates)))

    assert main([
        "--database", str(path), "dashboard", "--output", str(output), "--overwrite",
    ]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to generate dashboard\n"
    assert output.read_bytes() == original


def test_dashboard_import_is_lazy_for_trace_and_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    import builtins
    import importlib

    import glassbox.cli as cli

    path = tmp_path / "glassbox.sqlite3"
    _repository_with_trace(path).close()
    output = tmp_path / "card.html"
    original_import = builtins.__import__

    def import_module(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name == "glassbox.dashboard" or name.startswith("glassbox.dashboard."):
            pytest.fail("trace or export imported the dashboard")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", import_module)
    importlib.reload(cli)

    assert cli.main(["--database", str(path), "trace", TRACE_ID]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["trace"]["trace_id"] == TRACE_ID
    assert captured.err == ""
    assert cli.main([
        "--database", str(path), "export", "--decision", DECISION_ID,
        "--output", str(output),
    ]) == 0
    assert "Decision brief" in output.read_text(encoding="utf-8")
    captured = capsys.readouterr()
    assert captured.out == captured.err == ""


def test_export_command_writes_one_read_only_card(tmp_path: Path, capsys) -> None:
    from glassbox.cli import main

    database_path = tmp_path / "glassbox.sqlite3"
    database = _repository_with_trace(database_path)
    database.close()
    target = tmp_path / "card.html"
    arguments = [
        "--database",
        str(database_path),
        "export",
        "--decision",
        DECISION_ID,
        "--output",
        str(target),
    ]

    assert main(arguments) == 0
    capsys.readouterr()

    html = target.read_text(encoding="utf-8")
    assert "Decision brief" in html
    assert "Feedback is read-only" in html
    assert "<form" not in html


def test_export_command_rejects_missing_decision_and_accidental_overwrite(
    tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    database_path = tmp_path / "glassbox.sqlite3"
    database = _repository_with_trace(database_path)
    database.close()
    target = tmp_path / "card.html"
    arguments = [
        "--database",
        str(database_path),
        "export",
        "--decision",
        DECISION_ID,
        "--output",
        str(target),
    ]

    assert main(arguments[:4] + ["01ARZ3NDEKTSV4RRFFQ69G5FBK"] + arguments[5:]) == 1
    assert main(arguments) == 0
    assert main(arguments) == 2
    assert "unable to export decision" in capsys.readouterr().err


def test_eval_command_prints_result_and_returns_gate_status(tmp_path: Path, capsys) -> None:
    import yaml

    from glassbox.cli import main

    (tmp_path / "schema.json").write_text('{"type":"object","required":["urgency","action"]}')
    (tmp_path / "case.yaml").write_text(
        yaml.safe_dump({"case_id": "case-001", "input": {}, "expected_labels": {"urgency": "HIGH"}})
    )
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "target": "tests.eval.runner_target:run_case",
                "schema": "schema.json",
                "cases": ["case.yaml"],
                "gates": {"deterministic_pass_rate": 1.0},
            }
        )
    )

    assert main(["eval", "--suite", str(manifest)]) == 0
    assert json.loads(capsys.readouterr().out)["gates"]["passed"] is True


# --- `judge` command -------------------------------------------------------

@pytest.fixture
def judge_gate_files(tmp_path: Path) -> tuple[Path, Path]:
    report = tmp_path / "PRIVATE-report.json"
    report.write_text(json.dumps({
        "format_version": "judge_gate_report_v1",
        "status": "uncalibrated",
        "reason": "too_few_labels",
        "generated_at": "2026-11-10T12:00:00Z",
        "provider": "ollama",
        "model": "llama3.2",
        "rubric_version": "reasoning_quality_v1",
    }), encoding="utf-8")
    policy = tmp_path / "PRIVATE-policy.toml"
    policy.write_text(
        'format_version = "judge_gate_policy_v1"\n'
        'max_age_seconds = 604800\n'
        'expected_report_format = "judge_gate_report_v1"\n'
        'expected_rubric_version = "reasoning_quality_v1"\n',
        encoding="utf-8",
    )
    return report, policy


@pytest.mark.parametrize("status,reason,exit_code", [
    ("uncalibrated", "too_few_labels", 0),
    ("passed", "calibrated", 0),
    ("failed", "mean_score_below_threshold", 1),
])
def test_judge_verify_report_emits_only_safe_json_without_provider_imports(
    judge_gate_files: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, capsys,
    status: str, reason: str, exit_code: int,
) -> None:
    import builtins
    import importlib

    import glassbox.cli as cli

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name in {
            "glassbox.eval.judge", "glassbox.eval.judge_config",
            "glassbox.eval.judge_provider", "glassbox.eval.judge_models", "dotenv",
        }:
            pytest.fail(f"verify-report imported {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    importlib.reload(cli)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def]
            assert tz is UTC
            return datetime(2026, 11, 10, 12, tzinfo=UTC)

    monkeypatch.setattr(cli, "datetime", FixedDatetime)
    report, policy = judge_gate_files
    payload = json.loads(report.read_text(encoding="utf-8"))
    payload.update(status=status, reason=reason)
    report.write_text(json.dumps(payload), encoding="utf-8")

    assert cli.main([
        "judge", "verify-report", "--report", str(report), "--policy", str(policy),
    ]) == exit_code

    captured = capsys.readouterr()
    expected = {
        "age_seconds": 0,
        "generated_at": "2026-11-10T12:00:00Z",
        "model": "llama3.2",
        "provider": "ollama",
        "reason": reason,
        "rubric_version": "reasoning_quality_v1",
        "status": status,
    }
    assert json.loads(captured.out) == expected
    assert captured.out == json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
    assert captured.err == ""


@pytest.mark.parametrize("problem", ["invalid_report", "missing_report", "invalid_policy"])
def test_judge_verify_report_errors_are_generic_and_have_empty_stdout(
    judge_gate_files: tuple[Path, Path], capsys, problem: str,
) -> None:
    from glassbox.cli import main

    report, policy = judge_gate_files
    if problem == "missing_report":
        report.unlink()
    else:
        (policy if problem == "invalid_policy" else report).write_text(
            "PRIVATE_DECISION_CONTENT", encoding="utf-8"
        )

    assert main([
        "judge", "verify-report", "--report", str(report), "--policy", str(policy),
    ]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to verify judge report\n"


@pytest.mark.parametrize("problem", ["duplicate_keys", "deep_json", "deep_malformed_json"])
def test_judge_verify_report_unsafe_json_fails_safely_in_a_real_process(
    judge_gate_files: tuple[Path, Path], problem: str,
) -> None:
    report, policy = judge_gate_files
    private = "PRIVATE_DECISION_CONTENT"
    if problem == "duplicate_keys":
        payload = json.loads(report.read_text())
        payload.update(
            status="passed", reason="calibrated",
            generated_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        )
        text = (
            '{"status":"failed","reason":"mean_score_below_threshold",'
            f'"model":"{private}",' + json.dumps(payload)[1:]
        )
    else:
        text = "[" * 10000 + json.dumps(private)
        if problem == "deep_json":
            text += "]" * 10000
    report.write_text(text, encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable, "-m", "glassbox", "judge", "verify-report",
            "--report", str(report), "--policy", str(policy),
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr == "glassbox: unable to verify judge report\n"
    assert private not in result.stdout + result.stderr
    assert str(report) not in result.stdout + result.stderr


@pytest.mark.parametrize("options", [[], ["--report", "PRIVATE"], ["--policy", "PRIVATE"]])
def test_judge_verify_report_requires_both_paths(options: list[str], capsys) -> None:
    from glassbox.cli import main

    assert main(["judge", "verify-report", *options]) == 2

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to verify judge report\n"


@pytest.mark.parametrize("options", [
    [], ["--since", "7d", "--report", "PRIVATE"],
    ["--since", "7d", "--policy", "PRIVATE"],
    ["--report", "PRIVATE", "--policy", "PRIVATE"],
])
def test_judge_command_rejects_missing_since_or_verify_report_options_before_provider_imports(
    options: list[str], monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    import builtins

    from glassbox.cli import main

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name in {"glassbox.eval.judge", "glassbox.eval.judge_config"}:
            pytest.fail(f"invalid judge arguments imported {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)

    with pytest.raises(SystemExit) as exc:
        main(["judge", *options])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    if not options:
        assert "judge requires --since" in captured.err
    else:
        assert "error:" in captured.err


@pytest.mark.parametrize("command", ["judge", "trace", "export", "serve", "dashboard"])
def test_existing_commands_never_import_judge_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys, command: str,
) -> None:
    import builtins
    import importlib

    import glassbox.cli as cli

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        if name == "glassbox.eval.judge_gate":
            pytest.fail("existing command imported judge_gate")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)
    importlib.reload(cli)
    database_path = tmp_path / "glassbox.sqlite3"
    _repository_with_trace(database_path).close()
    prefix = ["--database", str(database_path)]

    if command == "judge":
        _patch_judge_config(monkeypatch)
        calls = _patch_run_judge(monkeypatch, _FakeJudgeReport(status="uncalibrated"))
        assert cli.main([*prefix, "judge", "--since", "7d"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "uncalibrated"
        assert len(calls) == 1
    elif command == "trace":
        assert cli.main([*prefix, "trace", TRACE_ID]) == 0
        assert json.loads(capsys.readouterr().out)["trace"]["trace_id"] == TRACE_ID
    elif command == "serve":
        calls = []
        import glassbox.web.server

        monkeypatch.setattr(
            glassbox.web.server, "run_server", lambda **kwargs: calls.append(kwargs)
        )
        assert cli.main(["serve", "--host", "127.0.0.1", "--port", "8787"]) == 0
        assert calls == [{"host": "127.0.0.1", "port": 8787}]
    else:
        output = tmp_path / f"{command}.html"
        options = ["--decision", DECISION_ID] if command == "export" else []
        assert cli.main([*prefix, command, *options, "--output", str(output)]) == 0
        html = output.read_text(encoding="utf-8")
        assert ("Decision brief" if command == "export" else "Static operations dashboard") in html


_LOOPBACK_CONFIG_ARGS = dict(
    provider="ollama",
    model="llama3",
    credential=None,
    base_url="http://127.0.0.1:11434",
    is_remote=False,
)

_REMOTE_CONFIG_ARGS = dict(
    provider="openai",
    model="gpt-4o",
    credential="test-secret",
    base_url="https://api.openai.com/v1",
    is_remote=True,
)


@dataclass(frozen=True)
class _FakeJudgeReport:
    """A minimal stand-in for `JudgeReport`: only `status`/`to_dict()` are used by the CLI."""

    status: str

    def to_dict(self) -> dict[str, object]:
        return {"status": self.status, "reason": "fake"}


def _patch_judge_config(monkeypatch: pytest.MonkeyPatch, **overrides: object) -> None:
    from glassbox.eval.judge_config import JudgeConfig

    values = dict(_LOOPBACK_CONFIG_ARGS)
    values.update(overrides)
    config = JudgeConfig(**values)  # type: ignore[arg-type]
    monkeypatch.setattr(
        "glassbox.eval.judge_config.load_judge_config",
        lambda project_root, environ: config,
    )


def _patch_judge_config_error(monkeypatch: pytest.MonkeyPatch, message: str) -> None:
    from glassbox.eval.judge_config import JudgeConfigError

    def _raise(project_root: Path, environ: object) -> None:
        raise JudgeConfigError(message)

    monkeypatch.setattr("glassbox.eval.judge_config.load_judge_config", _raise)


def test_judge_ignores_agent_cwd_env_and_uses_checkout_env(tmp_path, monkeypatch, capsys):
    import glassbox.cli as cli

    root = tmp_path / "glassbox"
    package = root / "glassbox"
    agent = tmp_path / "agent"
    package.mkdir(parents=True)
    agent.mkdir()
    (root / "pyproject.toml").write_text('[project]\nname = "glassbox"\n')
    (root / ".env").write_text("GLASSBOX_JUDGE_PROVIDER=ollama\n"
                               "GLASSBOX_JUDGE_MODEL=checkout-model\n"
                               "GLASSBOX_JUDGE_OLLAMA_URL=http://127.0.0.1:11434\n")
    (agent / ".env").write_text("GLASSBOX_JUDGE_PROVIDER=openai\n"
                                "GLASSBOX_JUDGE_MODEL=agent-model\nOPENAI_API_KEY=agent-key\n")
    for key in ("GLASSBOX_JUDGE_PROVIDER", "GLASSBOX_JUDGE_MODEL",
                "GLASSBOX_JUDGE_OLLAMA_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(cli, "__file__", str(package / "cli.py"))
    monkeypatch.chdir(agent)
    seen = []
    from glassbox.eval import judge_config

    original = judge_config.load_judge_config

    def capture(project_root, environ):
        config = original(project_root, environ)
        seen.append(config)
        return config

    monkeypatch.setattr(judge_config, "load_judge_config", capture)
    assert cli.main(["--database", str(tmp_path / "missing"), "judge", "--since", "7d"]) == 2
    assert seen[0].provider == "ollama"
    assert seen[0].model == "checkout-model"
    assert "agent-key" not in capsys.readouterr().err


@pytest.mark.parametrize("explicit", [False, True])
def test_installed_judge_uses_only_explicit_config_root_or_process_env(
    tmp_path, monkeypatch, capsys, explicit
):
    import glassbox.cli as cli
    from glassbox.eval import judge_config

    site = tmp_path / "site-packages"
    package = site / "glassbox"
    agent = tmp_path / "agent"
    config_root = tmp_path / "operator-config"
    package.mkdir(parents=True)
    agent.mkdir()
    config_root.mkdir()
    for directory, model in ((site, "site-model"), (agent, "agent-model"),
                             (config_root, "explicit-model")):
        (directory / ".env").write_text("GLASSBOX_JUDGE_PROVIDER=ollama\n"
                                        f"GLASSBOX_JUDGE_MODEL={model}\n"
                                        "GLASSBOX_JUDGE_OLLAMA_URL=http://127.0.0.1:11434\n")
    for key in ("GLASSBOX_JUDGE_PROVIDER", "GLASSBOX_JUDGE_MODEL", "GLASSBOX_JUDGE_OLLAMA_URL"):
        monkeypatch.delenv(key, raising=False)
    if not explicit:
        monkeypatch.setenv("GLASSBOX_JUDGE_PROVIDER", "ollama")
        monkeypatch.setenv("GLASSBOX_JUDGE_MODEL", "process-model")
        monkeypatch.setenv("GLASSBOX_JUDGE_OLLAMA_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(cli, "__file__", str(package / "cli.py"))
    monkeypatch.chdir(agent)
    original = judge_config.load_judge_config
    seen = []

    def capture(project_root, environ):
        config = original(project_root, environ)
        seen.append(config)
        return config

    monkeypatch.setattr(judge_config, "load_judge_config", capture)
    options = ["--config-root", str(config_root)] if explicit else []
    assert cli.main(["--database", str(tmp_path / "missing"), "judge", "--since", "7d",
                     *options]) == 2
    assert seen[0].model == ("explicit-model" if explicit else "process-model")
    capsys.readouterr()


def test_installed_judge_without_process_config_does_not_read_ambient_dotenv(
    tmp_path, monkeypatch, capsys
):
    import glassbox.cli as cli

    site = tmp_path / "site-packages"
    package = site / "glassbox"
    agent = tmp_path / "agent"
    package.mkdir(parents=True)
    agent.mkdir()
    contents = ("GLASSBOX_JUDGE_PROVIDER=ollama\nGLASSBOX_JUDGE_MODEL=ambient\n"
                "GLASSBOX_JUDGE_OLLAMA_URL=http://127.0.0.1:11434\n")
    (site / ".env").write_text(contents)
    (agent / ".env").write_text(contents)
    for key in ("GLASSBOX_JUDGE_PROVIDER", "GLASSBOX_JUDGE_MODEL", "GLASSBOX_JUDGE_OLLAMA_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(cli, "__file__", str(package / "cli.py"))
    monkeypatch.chdir(agent)
    assert cli.main(["judge", "--since", "7d"]) == 2
    assert "GLASSBOX_JUDGE_PROVIDER is required" in capsys.readouterr().err


@pytest.mark.parametrize("config_root", ["relative", "/nonexistent-glassbox-config-root"])
def test_judge_rejects_invalid_explicit_config_root(config_root, capsys):
    from glassbox.cli import main

    assert main(["judge", "--since", "7d", "--config-root", config_root]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to configure judge: invalid config root\n"


def _patch_run_judge(
    monkeypatch: pytest.MonkeyPatch, report: _FakeJudgeReport
) -> list[tuple[object, ...]]:
    calls: list[tuple[object, ...]] = []

    def fake_run_judge(database_path, config, decided_since, max_cases, allow_self_judge):  # type: ignore[no-untyped-def]
        calls.append((database_path, config, decided_since, max_cases, allow_self_judge))
        return report

    monkeypatch.setattr("glassbox.eval.judge.run_judge", fake_run_judge)
    return calls


def _patch_run_judge_raising(monkeypatch: pytest.MonkeyPatch, exc: BaseException) -> None:
    def fake_run_judge(database_path, config, decided_since, max_cases, allow_self_judge):  # type: ignore[no-untyped-def]
        raise exc

    monkeypatch.setattr("glassbox.eval.judge.run_judge", fake_run_judge)


def test_serve_export_and_eval_never_import_the_judge_module(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """`glassbox.eval.judge` pulls in the optional `dotenv` dependency and the
    judge/provider/egress stack; `serve`, `export`, and `eval` must never
    trigger loading it. Setting the sys.modules entry to `None` makes any
    attempted `import glassbox.eval.judge` raise `ImportError` immediately,
    so this test fails loudly if a future change adds such an import."""
    monkeypatch.setitem(sys.modules, "glassbox.eval.judge", None)

    from glassbox.cli import main

    database_path = tmp_path / "glassbox.sqlite3"
    database = _repository_with_trace(database_path)
    database.close()

    assert main(["serve", "--host", "127.0.0.1", "--port", "8787"]) == 2
    capsys.readouterr()

    output_path = tmp_path / "card.html"
    assert (
        main(
            [
                "--database",
                str(database_path),
                "export",
                "--decision",
                DECISION_ID,
                "--output",
                str(output_path),
            ]
        )
        == 0
    )
    capsys.readouterr()

    import yaml

    (tmp_path / "schema.json").write_text('{"type":"object","required":["urgency","action"]}')
    (tmp_path / "case.yaml").write_text(
        yaml.safe_dump({"case_id": "case-001", "input": {}, "expected_labels": {"urgency": "HIGH"}})
    )
    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "target": "tests.eval.runner_target:run_case",
                "schema": "schema.json",
                "cases": ["case.yaml"],
                "gates": {"deterministic_pass_rate": 1.0},
            }
        )
    )
    assert main(["eval", "--suite", str(manifest)]) == 0


def test_judge_command_returns_zero_for_an_uncalibrated_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)
    calls = _patch_run_judge(monkeypatch, _FakeJudgeReport(status="uncalibrated"))

    assert main(["judge", "--since", "7d"]) == 0

    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "uncalibrated"
    assert len(calls) == 1


def test_judge_command_returns_one_for_uncalibrated_when_calibration_is_required(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)
    _patch_run_judge(monkeypatch, _FakeJudgeReport(status="uncalibrated"))

    assert main(["judge", "--since", "7d", "--require-calibrated"]) == 1
    capsys.readouterr()


def test_judge_command_returns_one_for_a_calibrated_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)
    _patch_run_judge(monkeypatch, _FakeJudgeReport(status="failed"))

    assert main(["judge", "--since", "7d"]) == 1

    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "failed"


def test_judge_command_returns_two_on_a_preflight_configuration_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config_error(monkeypatch, "GLASSBOX_JUDGE_PROVIDER is required")

    assert main(["judge", "--since", "7d"]) == 2

    error = capsys.readouterr().err
    assert "GLASSBOX_JUDGE_PROVIDER is required" in error


def test_judge_command_passed_status_and_a_calibrated_run_return_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)
    _patch_run_judge(monkeypatch, _FakeJudgeReport(status="passed"))

    assert main(["judge", "--since", "7d", "--require-calibrated"]) == 0
    capsys.readouterr()


def test_judge_command_rejects_a_remote_provider_without_confirm_egress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch, **_REMOTE_CONFIG_ARGS)
    calls = _patch_run_judge(monkeypatch, _FakeJudgeReport(status="passed"))

    assert main(["judge", "--since", "7d"]) == 2

    assert calls == []
    error = capsys.readouterr().err
    assert "--confirm-egress" in error


def test_judge_command_allows_a_remote_provider_with_confirm_egress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch, **_REMOTE_CONFIG_ARGS)
    calls = _patch_run_judge(monkeypatch, _FakeJudgeReport(status="passed"))

    assert main(["judge", "--since", "7d", "--confirm-egress"]) == 0

    assert len(calls) == 1
    capsys.readouterr()


def test_judge_command_prints_the_preflight_disclosure_for_a_loopback_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """Loopback Ollama never requires `--confirm-egress`, but the same
    disclosure is still printed before `run_judge()` runs."""
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)
    _patch_run_judge(monkeypatch, _FakeJudgeReport(status="uncalibrated"))

    assert main(["judge", "--since", "7d"]) == 0

    error = capsys.readouterr().err
    assert "provider=ollama" in error
    assert "model=llama3" in error
    assert "base_url=http://127.0.0.1:11434" in error
    assert "calibration_backlog_count=0" in error
    assert "recent_gated_count=0" in error
    assert "deduplicated_total=0" in error
    assert "send_count=0" in error
    assert "self_judge_unverified_count=0" in error


def test_judge_command_returns_two_for_a_nonexistent_database_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """A mistyped --database path is exactly the class of preflight mistake this
    command's exit-code contract must catch: it must fail loudly with exit 2,
    never silently fabricate an empty database and report a hollow 0-candidate
    'uncalibrated' success."""
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    _patch_judge_config(monkeypatch)
    calls = _patch_run_judge(monkeypatch, _FakeJudgeReport(status="passed"))

    missing_path = tmp_path / "typo.sqlite3"

    assert main(["--database", str(missing_path), "judge", "--since", "7d"]) == 2

    assert calls == []
    assert not missing_path.exists()
    error = capsys.readouterr().err
    assert "unable to read judge candidates" in error


def test_judge_command_closes_the_preflight_connection_even_when_the_query_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """Regression test for the preflight connection leak fixed alongside this
    task: whatever happens during the preflight judge_candidates() read, the
    read-only connection opened for it must be closed before returning."""
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)
    calls = _patch_run_judge(monkeypatch, _FakeJudgeReport(status="passed"))

    close_calls: list[object] = []
    original_close = Database.close

    def tracking_close(self: Database) -> None:
        close_calls.append(self)
        original_close(self)

    monkeypatch.setattr(Database, "close", tracking_close)

    def raising_judge_candidates(self: Repository, cohort: object, decided_since: object) -> None:
        raise sqlite3.Error("simulated mid-query failure")

    monkeypatch.setattr(Repository, "judge_candidates", raising_judge_candidates)

    assert main(["judge", "--since", "7d"]) == 2

    assert len(close_calls) == 1
    assert calls == []
    error = capsys.readouterr().err
    assert "unable to read judge candidates" in error


def test_judge_command_rejects_an_invalid_duration(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)

    for invalid in ("7", "7x", "0d", "-1d", "1.5h", "d7"):
        with pytest.raises(SystemExit) as excinfo:
            main(["judge", "--since", invalid])
        assert excinfo.value.code == 2
        capsys.readouterr()


def test_judge_command_rejects_zero_or_negative_max_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)

    for invalid in ("0", "-1", "not-a-number"):
        with pytest.raises(SystemExit) as excinfo:
            main(["judge", "--since", "7d", "--max-cases", invalid])
        assert excinfo.value.code == 2
        capsys.readouterr()


def test_judge_command_passes_parsed_arguments_through_to_run_judge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)
    calls = _patch_run_judge(monkeypatch, _FakeJudgeReport(status="uncalibrated"))

    before = datetime.now(UTC)
    assert (
        main(
            [
                "judge",
                "--since",
                "30m",
                "--max-cases",
                "5",
                "--allow-self-judge",
            ]
        )
        == 0
    )
    after = datetime.now(UTC)
    capsys.readouterr()

    [(database_path, config, decided_since, max_cases, allow_self_judge)] = calls
    assert database_path == Path("glassbox.sqlite3")
    # `run_judge` now receives a precomputed cutoff (Finding 4), not the raw
    # `--since` duration -- the CLI resolves it once against "now" itself.
    assert isinstance(decided_since, datetime)
    assert before - timedelta(minutes=30) <= decided_since <= after - timedelta(minutes=30)
    assert max_cases == 5
    assert allow_self_judge is True


def test_judge_command_uses_an_identical_decided_since_for_disclosure_and_run_judge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """Regression test for Finding 4: the CLI's preflight disclosure query and
    the actual run_judge() call must use the exact same `decided_since` cutoff,
    not two independently computed values that could drift apart if a
    decision is written between the two calls."""
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)

    preflight_decided_since: list[object] = []
    original_judge_candidates = Repository.judge_candidates

    def spy_judge_candidates(self, cohort, decided_since):  # type: ignore[no-untyped-def]
        preflight_decided_since.append(decided_since)
        return original_judge_candidates(self, cohort, decided_since)

    monkeypatch.setattr(Repository, "judge_candidates", spy_judge_candidates)
    calls = _patch_run_judge(monkeypatch, _FakeJudgeReport(status="uncalibrated"))

    assert main(["judge", "--since", "7d"]) == 0
    capsys.readouterr()

    assert len(preflight_decided_since) == 1
    [(_, _, run_judge_decided_since, _, _)] = calls
    assert run_judge_decided_since == preflight_decided_since[0]


def test_judge_command_returns_two_when_run_judge_raises_a_missing_dependency_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """Regression test for Finding 1: an uncaught exception escaping
    run_judge() (a missing optional SDK extra, a provider-SDK constructor
    error, a SQLite error during persistence, ...) must exit 2 -- the
    operational-error code used elsewhere in this command -- never exit 1,
    which Python's own default for an uncaught exception collides with and
    which this command's documented exit-code contract reserves for an
    eligible calibrated-gate failure."""
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)
    _patch_run_judge_raising(monkeypatch, ModuleNotFoundError("No module named 'anthropic'"))

    assert main(["judge", "--since", "7d"]) == 2

    error = capsys.readouterr().err
    assert "judge run failed" in error
    assert "anthropic" in error


def test_judge_command_returns_two_when_run_judge_raises_a_generic_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    Database.open(tmp_path / "glassbox.sqlite3").close()
    _patch_judge_config(monkeypatch)
    _patch_run_judge_raising(
        monkeypatch, RuntimeError("simulated sqlite error while persisting the run")
    )

    assert main(["judge", "--since", "7d"]) == 2

    error = capsys.readouterr().err
    assert "judge run failed" in error
    assert "simulated sqlite error" in error


_P2_STORE_ROOT = Path(__file__).parents[1] / "glassbox" / "store"
_P2_JUDGE_TRACE_ID = "01ARZ3NDEKTSV4RRFFQ69G5FCA"
_P2_JUDGE_DECISION_ID = "01ARZ3NDEKTSV4RRFFQ69G5FCB"
_P2_JUDGE_TIMESTAMP = "2026-09-07T12:00:00Z"


def _create_released_p2_database(path: Path) -> None:
    """Write a database at the released P2 (strict schema + `feedback` table)
    fingerprint, before the P3 judge-calibration columns existed -- mirrors
    the fixture in ``tests/store/test_database.py``'s
    ``_create_released_p2_database`` (Task 1), duplicated here rather than
    imported since the ``tests`` tree has no ``__init__.py`` packages to
    import across reliably."""
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            (_P2_STORE_ROOT / "migrations" / "001_initial.sql").read_text(encoding="utf-8")
        )
        connection.executescript(
            (_P2_STORE_ROOT / "migrations" / "002_feedback.sql").read_text(encoding="utf-8")
        )
        connection.execute(
            """
            INSERT INTO traces (
                trace_id, agent_name, agent_version, started_at, status, environment
            )
            VALUES (?, 'agent', 'version', ?, 'ok', 'dev')
            """,
            (_P2_JUDGE_TRACE_ID, _P2_JUDGE_TIMESTAMP),
        )
        connection.execute(
            """
            INSERT INTO decisions (
                decision_id, trace_id, agent_name, agent_version, entity_type, entity_id,
                decision_type, recommendation, rationale, rationale_citations, confidence,
                alternatives_considered, decided_at
            ) VALUES (?, ?, 'agent', 'version', 'sku_dc', 'sku-1', 'flag_exception',
                      '{}', 'reason', '[]', 0.5, '[]', ?)
            """,
            (_P2_JUDGE_DECISION_ID, _P2_JUDGE_TRACE_ID, _P2_JUDGE_TIMESTAMP),
        )
        connection.commit()
    finally:
        connection.close()


def test_judge_command_preflight_upgrades_a_legitimate_p2_database_to_p3(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """Regression test for Finding 2: commit ffb22ea switched the preflight
    read to Database.open_read_only(), which only accepts the database's
    exact *current* schema fingerprint and has no upgrade logic. Every user
    with a not-yet-upgraded P2 (or older) database got a misleading
    "unsupported schema" error on their very first `glassbox judge`
    invocation. The preflight read must use Database.open() (write-mode,
    with upgrade logic) once the path is confirmed to exist, exactly like
    every other Glassbox command -- so a legitimate P2 database still
    upgrades correctly, and the missing/typo'd-path case (the bug ffb22ea
    fixed) still fails fast without creating anything."""
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    database_path = tmp_path / "glassbox.sqlite3"
    _create_released_p2_database(database_path)
    _patch_judge_config(monkeypatch)
    calls = _patch_run_judge(monkeypatch, _FakeJudgeReport(status="uncalibrated"))

    exit_code = main(["--database", str(database_path), "judge", "--since", "7d"])
    error = capsys.readouterr().err

    assert exit_code == 0, error
    assert "unsupported schema" not in error
    assert len(calls) == 1

    # open_read_only() only accepts the exact current (P3) schema
    # fingerprint, so a successful open here proves the upgrade actually
    # happened during the preflight read.
    upgraded = Database.open_read_only(database_path)
    upgraded.close()


def test_judge_command_preflight_discloses_the_self_judge_unverified_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """Regression test for Finding 3: a candidate decision with no recorded
    LLM span model must be visible in the CLI's preflight disclosure --
    before egress -- not only in the final JudgeReport after a run has
    already happened."""
    from glassbox.cli import main

    monkeypatch.chdir(tmp_path)
    database_path = tmp_path / "glassbox.sqlite3"
    database = Database.open(database_path)
    repository = Repository(database)
    decided_at = datetime.now(UTC) - timedelta(minutes=5)
    trace_id = "01ARZ3NDEKTSV4RRFFQ69G5FDA"
    decision_id = "01ARZ3NDEKTSV4RRFFQ69G5FDB"
    repository.write_event(
        TraceEvent(
            trace_id=trace_id,
            agent_name="replenishment-triage",
            agent_version="test",
            started_at=decided_at,
            ended_at=decided_at,
            environment="dev",
        )
    )
    repository.write_event(
        DecisionEvent(
            decision_id=decision_id,
            trace_id=trace_id,
            agent_name="replenishment-triage",
            agent_version="test",
            entity_type="exception",
            entity_id="EXC-1",
            decision_type="triage",
            recommendation={"action": "review"},
            rationale="No LLM span recorded for this decision.",
            rationale_citations=(),
            confidence=0.8,
            alternatives_considered=(),
            decided_at=decided_at,
        )
    )
    database.close()

    _patch_judge_config(monkeypatch)
    _patch_run_judge(monkeypatch, _FakeJudgeReport(status="uncalibrated"))

    assert main(["--database", str(database_path), "judge", "--since", "1d"]) == 0

    error = capsys.readouterr().err
    assert "recent_gated_count=1" in error
    assert "self_judge_unverified_count=1" in error


@pytest.mark.parametrize("replace", [False, True])
def test_schedule_install_delegates_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace: bool,
) -> None:
    from glassbox.cli import main
    from glassbox.ops.scheduler import DriftScheduleSettings

    home = tmp_path / "home"
    database = tmp_path / "monitor.sqlite3"
    policy = tmp_path / "drift.toml"
    calls: list[DriftScheduleSettings] = []
    launchctl_calls: list[tuple[object, dict[str, object]]] = []
    monkeypatch.setattr("glassbox.cli.sys.platform", "darwin")
    monkeypatch.setattr("glassbox.cli.Path.home", lambda: home)
    monkeypatch.setattr("glassbox.cli.os.getuid", lambda: 501)

    def run(arguments, **kwargs):  # type: ignore[no-untyped-def]
        launchctl_calls.append((arguments, kwargs))
        return subprocess.CompletedProcess(arguments, 0, stdout="private output")

    def install(settings, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(settings)
        assert kwargs["replace"] is replace
        assert kwargs["platform"] == "darwin"
        assert kwargs["uid"] == 501
        kwargs["run_launchctl"](["bootstrap", "gui/501", str(settings.plist_path)])

    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr("glassbox.ops.scheduler.install_drift_schedule", install)
    assert main([
        "schedule", "install-drift", "--database", str(database), "--agent", "agent",
        "--policy", str(policy), *(["--replace"] if replace else []),
    ]) == 0
    assert calls == [DriftScheduleSettings(
        database, "agent", policy, Path(sys.executable).absolute(),
        home / "Library/LaunchAgents/com.glassbox.drift-monitor.plist",
        home / "Library/Logs/Glassbox",
    )]
    assert launchctl_calls == [(
        ["launchctl", "bootstrap", "gui/501", str(calls[0].plist_path)],
        {"check": True, "capture_output": True, "text": True},
    )]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX virtualenv symlink layout")
def test_schedule_preserves_symlinked_venv_python_and_importable_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sysconfig
    import venv

    from glassbox.cli import main
    from glassbox.ops.scheduler import DriftScheduleSettings

    environment = tmp_path / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
    executable = environment / "bin/python"
    assert executable.is_symlink()
    packages = environment / "lib" / (
        f"python{sys.version_info.major}.{sys.version_info.minor}"
    ) / "site-packages"
    # Make this checkout and its installed dependencies available only through
    # the virtualenv's site configuration, independently of cwd/PYTHONPATH.
    (packages / "glassbox-test.pth").write_text(
        f"{Path(__file__).resolve().parents[1]}\n{sysconfig.get_path('purelib')}\n"
    )
    calls: list[DriftScheduleSettings] = []
    monkeypatch.setattr("glassbox.cli.sys.executable", str(executable))
    monkeypatch.setattr("glassbox.cli.sys.platform", "darwin")
    monkeypatch.setattr("glassbox.cli.Path.home", lambda: tmp_path / "home")
    monkeypatch.setattr(
        "glassbox.ops.scheduler.install_drift_schedule",
        lambda settings, **_: calls.append(settings),
    )
    assert main([
        "schedule", "install-drift", "--database", str(tmp_path / "db"),
        "--agent", "agent", "--policy", str(tmp_path / "policy"),
    ]) == 0
    assert calls[0].executable == executable
    result = subprocess.run(
        [str(calls[0].executable), "-I", "-c",
         "import sys, glassbox.ops.scheduler_runner as runner; "
         "print(sys.prefix); print(runner.__name__)"],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    )
    assert result.stdout.splitlines() == [str(environment), "glassbox.ops.scheduler_runner"]


@pytest.mark.parametrize("state,hour,minute", [
    ("not_installed", None, None), ("installed_not_loaded", 9, 0),
    ("loaded", 9, 0), ("unavailable", 9, 0),
])
def test_schedule_status_prints_only_safe_sorted_compact_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    state: str, hour: int | None, minute: int | None,
) -> None:
    from glassbox.cli import main
    from glassbox.ops.scheduler import SchedulerStatus

    monkeypatch.setattr("glassbox.cli.sys.platform", "darwin")
    monkeypatch.setattr("glassbox.cli.Path.home", lambda: tmp_path)
    logs = tmp_path / "Library/Logs/Glassbox"
    stdout = logs / "drift-monitor.stdout.log" if hour is not None else None
    stderr = logs / "drift-monitor.stderr.log" if hour is not None else None

    def status(settings, **kwargs):  # type: ignore[no-untyped-def]
        assert settings.plist_path == (
            tmp_path / "Library/LaunchAgents/com.glassbox.drift-monitor.plist"
        )
        return SchedulerStatus(state, hour, minute, stdout, stderr)

    monkeypatch.setattr("glassbox.ops.scheduler.drift_schedule_status", status)
    assert main(["schedule", "status-drift"]) == (2 if state == "unavailable" else 0)
    output = capsys.readouterr()
    expected = {"state": state, "hour": hour, "minute": minute,
                "stdout_log": str(stdout) if stdout else None,
                "stderr_log": str(stderr) if stderr else None}
    assert output.out == json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
    assert output.err == ""


@pytest.mark.parametrize("agent", ["-agent", "--agent"])
def test_schedule_install_rejects_option_like_agent_before_launchctl_or_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    agent: str,
) -> None:
    from glassbox.cli import main

    monkeypatch.setattr("glassbox.cli.sys.platform", "darwin")
    monkeypatch.setattr("glassbox.cli.Path.home", lambda: tmp_path)
    monkeypatch.setattr("glassbox.cli.subprocess.run", lambda *_, **__: pytest.fail(
        "invalid agent must not invoke launchctl"
    ))
    database = tmp_path / "database.sqlite3"
    database.touch()
    policy = Path(__file__).parents[1] / "glassbox/eval/policies/drift_v2.toml"
    assert main([
        "schedule", "install-drift", "--database", str(database), f"--agent={agent}",
        "--policy", str(policy),
    ]) == 2
    assert capsys.readouterr() == ("", "glassbox: unable to run scheduler command\n")
    assert not (tmp_path / "Library").exists()


@pytest.mark.parametrize("streams", [("stdout",), ("stderr",), ("stdout", "stderr")])
def test_schedule_status_never_displays_secret_from_altered_log_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    streams: tuple[str, ...],
) -> None:
    import plistlib

    from glassbox.cli import main
    from glassbox.ops.scheduler import OWNERSHIP_MARKER, SCHEDULER_LABEL

    monkeypatch.setattr("glassbox.cli.sys.platform", "darwin")
    monkeypatch.setattr("glassbox.cli.Path.home", lambda: tmp_path)
    monkeypatch.setattr("glassbox.cli.subprocess.run", lambda *_, **__: pytest.fail(
        "invalid log metadata must not invoke launchctl"
    ))
    secret = "PRIVATE_LOG_PARENT"
    path = tmp_path / "Library/LaunchAgents" / f"{SCHEDULER_LABEL}.plist"
    path.parent.mkdir(parents=True)
    argv = []
    for stream in ("stdout", "stderr"):
        directory = tmp_path / secret if stream in streams else tmp_path / "Library/Logs/Glassbox"
        argv.extend([f"--{stream}-log", str(directory / f"drift-monitor.{stream}.log")])
    path.write_bytes(plistlib.dumps({
        "Label": SCHEDULER_LABEL, "Comment": OWNERSHIP_MARKER,
        "StartCalendarInterval": {"Hour": 9, "Minute": 0}, "ProgramArguments": argv,
    }))
    original = path.read_bytes()
    assert main(["schedule", "status-drift"]) == 2
    assert capsys.readouterr() == ("", "glassbox: unable to run scheduler command\n")
    assert path.read_bytes() == original


def test_schedule_remove_delegates_without_drift_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from glassbox.cli import main

    calls: list[Path] = []
    monkeypatch.setattr("glassbox.cli.sys.platform", "darwin")
    monkeypatch.setattr("glassbox.cli.Path.home", lambda: tmp_path)
    monkeypatch.setattr("glassbox.cli.os.getuid", lambda: 501)

    def remove(settings, **kwargs):  # type: ignore[no-untyped-def]
        assert kwargs["platform"] == "darwin"
        assert kwargs["uid"] == 501
        calls.append(settings.plist_path)

    monkeypatch.setattr("glassbox.ops.scheduler.remove_drift_schedule", remove)
    assert main(["schedule", "remove-drift"]) == 0
    assert calls == [tmp_path / "Library/LaunchAgents/com.glassbox.drift-monitor.plist"]
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("operation", ["install-drift", "status-drift", "remove-drift"])
@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_schedule_non_macos_does_no_import_preflight_or_launchctl_work(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    operation: str, platform: str,
) -> None:
    import builtins

    from glassbox.cli import main

    original_import = builtins.__import__

    def guarded_import(name, *args, **kwargs):  # type: ignore[no-untyped-def]
        assert not name.startswith("glassbox.ops")
        return original_import(name, *args, **kwargs)

    def unexpected(*args, **kwargs):  # type: ignore[no-untyped-def]
        pytest.fail("unsupported platform must do no scheduler work")

    monkeypatch.setattr("glassbox.cli.sys.platform", platform)
    monkeypatch.setattr("glassbox.cli.Path.home", unexpected)
    monkeypatch.setattr("glassbox.cli.os.getuid", unexpected)
    monkeypatch.setattr("subprocess.run", unexpected)
    monkeypatch.setattr("glassbox.eval.drift.load_policy", unexpected)
    monkeypatch.setattr(builtins, "__import__", guarded_import)
    arguments = ["schedule", operation]
    if operation == "install-drift":
        arguments += ["--database", "/absent/db", "--agent", "agent",
                      "--policy", "/absent/policy"]
    assert main(arguments) == 2
    assert capsys.readouterr() == ("", "glassbox: scheduler is only available on macOS\n")


@pytest.mark.parametrize("operation,function", [
    ("install-drift", "install_drift_schedule"),
    ("status-drift", "drift_schedule_status"),
    ("remove-drift", "remove_drift_schedule"),
])
@pytest.mark.parametrize("error_kind", ["scheduler", "os", "subprocess", "value"])
def test_schedule_errors_have_fixed_safe_copy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    operation: str, function: str, error_kind: str,
) -> None:
    from glassbox.cli import main
    from glassbox.ops.scheduler import SchedulerError

    secret = "https://discord.com/api/webhooks/123/SECRET /private/customer.sqlite3"
    errors = {"scheduler": SchedulerError(secret), "os": OSError(secret),
              "subprocess": subprocess.CalledProcessError(1, [secret], output=secret),
              "value": ValueError(secret)}

    def fail(*args, **kwargs):  # type: ignore[no-untyped-def]
        raise errors[error_kind]

    monkeypatch.setattr("glassbox.cli.sys.platform", "darwin")
    monkeypatch.setattr(f"glassbox.ops.scheduler.{function}", fail)
    arguments = ["schedule", operation]
    if operation == "install-drift":
        arguments += ["--database", "/absent/db", "--agent", "agent",
                      "--policy", "/absent/policy"]
    assert main(arguments) == 2
    assert capsys.readouterr() == ("", "glassbox: unable to run scheduler command\n")


@pytest.mark.parametrize("missing", ["--database", "--agent", "--policy"])
def test_schedule_install_requires_explicit_inputs(missing: str) -> None:
    from glassbox.cli import main

    values = {"--database": "/abs/db", "--agent": "agent", "--policy": "/abs/policy"}
    arguments = ["schedule", "install-drift"]
    for flag, value in values.items():
        if flag != missing:
            arguments += [flag, value]
    with pytest.raises(SystemExit) as error:
        main(arguments)
    assert error.value.code == 2
def test_drift_verify_report_missing_files_is_generic(tmp_path, capsys):
    from glassbox import cli

    assert cli.main(["drift", "verify-report", "--report", str(tmp_path / "missing"),
                     "--policy", str(tmp_path / "policy")]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "glassbox: unable to verify drift report\n"


def test_drift_verify_report_success_and_failure_status(tmp_path, capsys):
    from datetime import UTC, datetime

    from glassbox import cli

    report = tmp_path / "report.json"
    policy = tmp_path / "policy.toml"
    policy.write_text(
        'format_version = "drift_gate_policy_v1"\nmax_age_seconds = 604800\n'
        'expected_report_format = "drift_gate_report_v1"\n'
        'expected_agent_name = "agent"\nexpected_policy_version = "drift_v2"\n'
        'expected_policy_hash = "' + 'a' * 64 + '"\n'
        'expected_signals = ["confidence"]\n'
    )
    data = {
        "format_version": "drift_gate_report_v1", "status": "healthy", "reason": None,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "agent_name": "agent", "policy_version": "drift_v2", "policy_hash": "a" * 64,
        "baseline_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
        "signals": [{"name": "confidence", "status": "healthy", "reason": None,
                     "baseline_count": 500, "recent_count": 200}],
    }
    args = ["drift", "verify-report", "--report", str(report), "--policy", str(policy)]
    for status, code in [("healthy", 0), ("drift_detected", 1)]:
        data["status"] = status
        data["signals"][0]["status"] = status
        report.write_text(json.dumps(data))
        assert cli.main(args) == code
        assert json.loads(capsys.readouterr().out)["status"] == status


def test_drift_verify_report_does_not_load_command_dependencies(tmp_path):
    import subprocess
    import sys

    code = """\
import sys
from glassbox.cli import main
status = main(['drift', 'verify-report', '--report', sys.argv[1], '--policy', sys.argv[2]])
blocked = ('glassbox.store', 'glassbox.web.server', 'glassbox.eval.drift',
           'glassbox.eval.judge', 'dotenv')
assert not any(name in sys.modules for name in blocked)
assert status == 2
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path / "report"), str(tmp_path / "policy")],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
