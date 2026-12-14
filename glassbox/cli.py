"""Read-only command-line inspection of persisted Glassbox traces."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tomllib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from glassbox.store import TraceTree

_DURATION_PATTERN = re.compile(r"^([1-9][0-9]*)([mhd])$")


def main(argv: Sequence[str] | None = None) -> int:
    """Run the Glassbox inspection command and return its process status."""
    parser = argparse.ArgumentParser(prog="glassbox")
    parser.add_argument(
        "--database",
        default=os.environ.get("GLASSBOX_DATABASE", "glassbox.sqlite3"),
        help="existing Glassbox SQLite database (default: GLASSBOX_DATABASE or glassbox.sqlite3)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    trace_command = commands.add_parser("trace", help="print one persisted trace tree as JSON")
    trace_command.add_argument("trace_id")
    export_command = commands.add_parser("export", help="write one static Decision Card HTML file")
    export_command.add_argument("--decision", required=True)
    export_command.add_argument("--output", required=True)
    export_command.add_argument("--live-base-url")
    export_command.add_argument("--overwrite", action="store_true")
    dashboard_command = commands.add_parser(
        "dashboard", help="write a static operations dashboard HTML file"
    )
    dashboard_command.add_argument("--output", required=True)
    dashboard_command.add_argument("--overwrite", action="store_true")
    eval_command = commands.add_parser("eval", help="run one deterministic evaluation suite")
    eval_command.add_argument("--suite", required=True)
    serve_command = commands.add_parser("serve", help="run the local Glassbox web server")
    serve_command.add_argument("--host", default="127.0.0.1")
    serve_command.add_argument("--port", type=int, default=8787)
    judge_command = commands.add_parser(
        "judge", help="run the calibrated LLM reasoning-quality judge"
    )
    judge_command.add_argument("--since", type=_parse_duration)
    judge_command.add_argument("judge_action", nargs="?", choices=["verify-report"])
    judge_command.add_argument("--report", type=Path)
    judge_command.add_argument("--policy", type=Path)
    judge_command.add_argument("--max-cases", type=_parse_max_cases, default=None)
    judge_command.add_argument("--allow-self-judge", action="store_true")
    judge_command.add_argument("--confirm-egress", action="store_true")
    judge_command.add_argument("--require-calibrated", action="store_true")
    judge_command.add_argument("--config-root", type=Path,
                               help="explicit directory containing judge .env")
    drift_command = commands.add_parser("drift", help="create or inspect agent drift reports")
    drift_command.add_argument("--agent", dest="report_agent")
    drift_command.add_argument("--policy", type=Path)
    drift_subcommands = drift_command.add_subparsers(dest="drift_command")
    verify_command = drift_subcommands.add_parser("verify-report")
    verify_command.add_argument("--report", type=Path, required=True)
    verify_command.add_argument("--policy", dest="verify_policy", type=Path, required=True)
    baseline_command = drift_subcommands.add_parser(
        "baseline", help="materialize an immutable baseline"
    )
    baseline_command.add_argument("--agent", dest="baseline_agent", required=True)
    baseline_command.add_argument("--policy", dest="baseline_policy", type=Path)
    baseline_command.add_argument("--start", required=True, help="UTC ...Z start, inclusive")
    baseline_command.add_argument(
        "--end", required=True, help="UTC ...Z end, exclusive; [start, end)"
    )
    baseline_command.add_argument("--supersede-baseline", action="store_true")
    outcomes_command = commands.add_parser("outcomes", help="import or reconcile deferred outcomes")
    outcomes_subcommands = outcomes_command.add_subparsers(dest="outcomes_command", required=True)
    outcomes_import = outcomes_subcommands.add_parser(
        "import", help="import observed JSONL outcomes"
    )
    outcomes_import.add_argument("--input", type=Path, required=True)
    outcomes_import.add_argument("--rejects", type=Path, required=True)
    outcomes_import.add_argument("--policy", type=Path)
    outcomes_report = outcomes_subcommands.add_parser("report", help="print reconciliation metrics")
    outcomes_report.add_argument("--policy", type=Path)
    counterfactual_command = commands.add_parser(
        "counterfactual", help="run or inspect offline prompt experiments"
    )
    counterfactual_subcommands = counterfactual_command.add_subparsers(
        dest="counterfactual_command", required=True
    )
    counterfactual_run = counterfactual_subcommands.add_parser(
        "run", help="run a counterfactual prompt over recent decisions"
    )
    counterfactual_run.add_argument("--prompt", type=Path, required=True)
    counterfactual_run.add_argument("--since", type=_parse_duration, required=True)
    counterfactual_run.add_argument("--max-cases", type=_parse_max_cases)
    counterfactual_run.add_argument("--blob-dir", type=Path)
    counterfactual_run.add_argument("--confirm-egress", action="store_true")
    counterfactual_run.add_argument("--outcome-policy", type=Path)
    counterfactual_report_parser = counterfactual_subcommands.add_parser(
        "report", help="print one persisted counterfactual run as JSON"
    )
    counterfactual_report_parser.add_argument("--run", required=True)
    schedule_command = commands.add_parser("schedule", help="manage macOS daily drift monitoring")
    schedule_subcommands = schedule_command.add_subparsers(dest="schedule_command", required=True)
    schedule_install = schedule_subcommands.add_parser(
        "install-drift", help="install the daily 09:00 local drift job"
    )
    schedule_install.add_argument("--database", type=Path, required=True)
    schedule_install.add_argument("--agent", required=True)
    schedule_install.add_argument("--policy", type=Path, required=True)
    schedule_install.add_argument("--replace", action="store_true")
    schedule_subcommands.add_parser("status-drift", help="print safe scheduler status as JSON")
    schedule_subcommands.add_parser("remove-drift", help="remove the managed drift job")
    arguments = parser.parse_args(argv)

    if arguments.command == "drift" and arguments.drift_command == "verify-report":
        from glassbox.eval.drift_gate import DriftGateError, verify_drift_gate_report

        try:
            drift_gate_result = verify_drift_gate_report(
                arguments.report, arguments.verify_policy, clock=lambda: datetime.now(UTC)
            )
        except DriftGateError:
            print("glassbox: unable to verify drift report", file=sys.stderr)
            return 2
        print(json.dumps(drift_gate_result.to_dict(), sort_keys=True, separators=(",", ":")))
        return drift_gate_result.exit_code

    from glassbox.eval.runner import run_suite
    from glassbox.store import Database, ReadOnlyDatabaseError, Repository
    from glassbox.web.export import ExportError, render_decision_export, write_decision_export
    from glassbox.web.read_service import ReadService
    from glassbox.web.server import run_server

    if arguments.command == "judge" and arguments.judge_action == "verify-report":
        from glassbox.eval.judge_gate import JudgeGateError, verify_judge_gate_report

        if arguments.report is None or arguments.policy is None:
            print("glassbox: unable to verify judge report", file=sys.stderr)
            return 2
        try:
            result = verify_judge_gate_report(
                arguments.report, arguments.policy, clock=lambda: datetime.now(UTC)
            )
        except JudgeGateError:
            print("glassbox: unable to verify judge report", file=sys.stderr)
            return 2
        print(json.dumps(result.to_dict(), sort_keys=True, separators=(",", ":")))
        return result.exit_code

    if arguments.command == "schedule":
        if sys.platform != "darwin":
            print("glassbox: scheduler is only available on macOS", file=sys.stderr)
            return 2

        from glassbox.ops.scheduler import (
            DriftScheduleSettings,
            SchedulerError,
            drift_schedule_status,
            install_drift_schedule,
            remove_drift_schedule,
        )

        def run_launchctl(command: Sequence[str]) -> str:
            return subprocess.run(
                ["launchctl", *command], check=True, capture_output=True, text=True
            ).stdout

        def run_launchctl_mutation(command: Sequence[str]) -> None:
            run_launchctl(command)

        try:
            library = Path.home() / "Library"
            settings = DriftScheduleSettings(
                database_path=Path(arguments.database),
                agent_name=getattr(arguments, "agent", ""),
                policy_path=getattr(arguments, "policy", Path()),
                executable=Path(sys.executable).absolute(),
                plist_path=library / "LaunchAgents/com.glassbox.drift-monitor.plist",
                logs_directory=library / "Logs/Glassbox",
            )
            uid = os.getuid()
            if arguments.schedule_command == "install-drift":
                install_drift_schedule(
                    settings, replace=arguments.replace, platform=sys.platform,
                    uid=uid, run_launchctl=run_launchctl_mutation,
                )
            elif arguments.schedule_command == "status-drift":
                status = drift_schedule_status(
                    settings, platform=sys.platform, uid=uid, run_launchctl=run_launchctl,
                )
                print(json.dumps({
                    "state": status.state, "hour": status.hour, "minute": status.minute,
                    "stdout_log": str(status.stdout_log) if status.stdout_log is not None else None,
                    "stderr_log": str(status.stderr_log) if status.stderr_log is not None else None,
                }, sort_keys=True, separators=(",", ":")))
                return 2 if status.state == "unavailable" else 0
            else:
                remove_drift_schedule(
                    settings, platform=sys.platform, uid=uid,
                    run_launchctl=run_launchctl_mutation,
                )
            return 0
        except (SchedulerError, OSError, subprocess.SubprocessError, ValueError):
            print("glassbox: unable to run scheduler command", file=sys.stderr)
            return 2

    if arguments.command == "counterfactual":
        try:
            # Optional dependencies can be absent. Their import errors must
            # obey the same non-disclosing command boundary as run errors.
            from glassbox.eval.counterfactual import (
                CounterfactualReport,
                load_outcome_policy,
                load_prompt_artifact,
                run_counterfactual,
            )
            from glassbox.eval.counterfactual_config import (
                CounterfactualConfigError,
                load_counterfactual_config,
            )
            from glassbox.eval.counterfactual_provider import create_counterfactual_provider

            database_path = Path(arguments.database)
            if arguments.counterfactual_command == "report":
                database = Database.open_read_only(database_path)
                try:
                    detail = Repository(database).counterfactual_run_detail(arguments.run)
                finally:
                    database.close()
                if detail is None:
                    raise ValueError("unknown run")
                statuses = tuple(item.outcome_status for item in detail.results)
                counterfactual_result_report = CounterfactualReport(
                    detail.run, detail.results, statuses
                )
                print(json.dumps(counterfactual_result_report.to_dict(),
                                 sort_keys=True, separators=(",", ":")))
                return 0

            try:
                counterfactual_config = load_counterfactual_config(
                    Path(__file__).resolve().parents[1], os.environ
                )
            except CounterfactualConfigError as error:
                # These messages name the setting at fault and never include its value.
                print(f"glassbox: {error}", file=sys.stderr)
                return 2
            prompt = load_prompt_artifact(arguments.prompt)
            counterfactual_policy = load_outcome_policy(
                arguments.outcome_policy
                or Path(__file__).parent / "eval/policies/reconciliation_v2.toml"
            )
            if not database_path.is_file():
                raise ValueError("missing database")
            as_of = datetime.now(UTC)
            decided_since = as_of - arguments.since
            database = Database.open_read_only(database_path)
            try:
                counterfactual_candidates = Repository(database).counterfactual_candidates(
                    decided_since, counterfactual_policy.policy_hash
                )
                eligible = tuple(
                    candidate for candidate in counterfactual_candidates
                    if candidate.decision.event.decided_at <= as_of
                )
                selected = (
                    eligible if arguments.max_cases is None
                    else eligible[:arguments.max_cases]
                )
            finally:
                database.close()
            capture_count = sum(
                candidate.trace.input_ref is not None
                for candidate in selected
            ) if (arguments.blob_dir is not None and
                  prompt.capture_input_contract == "input_only_no_prior_outputs") else 0
            print(
                "glassbox: counterfactual preflight disclosure -- "
                f"provider={_safe_disclosure_value(counterfactual_config.provider)} "
                f"model={_safe_disclosure_value(counterfactual_config.model)} "
                f"base_url={_safe_disclosure_value(counterfactual_config.base_url)} "
                f"prompt_version={_safe_disclosure_value(prompt.prompt_version)} "
                f"prompt_hash={prompt.prompt_hash} "
                f"selected_count={len(selected)} capture_count={capture_count}",
                file=sys.stderr,
            )
            if counterfactual_config.is_remote and not arguments.confirm_egress:
                print(
                    "glassbox: remote counterfactual provider requires --confirm-egress "
                    "before any decision data leaves this machine; no request was sent",
                    file=sys.stderr,
                )
                return 2
            counterfactual_result_report = run_counterfactual(
                database_path, counterfactual_config, prompt, counterfactual_policy, decided_since,
                arguments.max_cases, arguments.blob_dir,
                clock=lambda: as_of, provider_factory=create_counterfactual_provider,
                preselected_candidates=selected,
            )
            print(json.dumps(counterfactual_result_report.to_dict(),
                             sort_keys=True, separators=(",", ":")))
            return 0 if counterfactual_result_report.succeeded_count else 2
        except Exception:
            # This command can touch optional SDKs and operator-selected files.
            # Never turn their exception text into a credential or path leak.
            print("glassbox: unable to run counterfactual command", file=sys.stderr)
            return 2

    if arguments.command == "outcomes":
        from glassbox.eval.reconciliation import (
            ReconciliationError,
            default_policy_path,
            import_outcomes,
            run_reconciliation_report,
        )
        from glassbox.eval.reconciliation import (
            load_policy as load_reconciliation_policy,
        )
        from glassbox.store.database import TimestampMigrationError

        try:
            reconciliation_policy = load_reconciliation_policy(
                arguments.policy or default_policy_path()
            )
            database_path = Path(arguments.database)
            if arguments.outcomes_command == "import":
                if not database_path.is_file():
                    raise OSError("existing database required")
                summary = import_outcomes(
                    database_path, arguments.input, arguments.rejects, reconciliation_policy,
                    clock=lambda: datetime.now(UTC),
                )
                outcomes_payload = summary.to_dict()
                exit_code = 1 if summary.rejected else 0
            else:
                outcomes_payload = run_reconciliation_report(
                    database_path, reconciliation_policy, clock=lambda: datetime.now(UTC),
                ).to_dict()
                exit_code = 0
        except (
            ReconciliationError, ReadOnlyDatabaseError, TimestampMigrationError,
            OSError, sqlite3.Error, UnicodeError, ValueError,
        ):
            print("glassbox: unable to run outcomes command", file=sys.stderr)
            return 2
        print(json.dumps(outcomes_payload, sort_keys=True, separators=(",", ":")))
        return exit_code

    if arguments.command == "drift":
        from glassbox.eval.drift import (
            DriftPolicyError,
            _timestamp,
            create_baseline,
            default_policy_path,
            load_policy,
            run_drift_report,
        )
        from glassbox.store.database import TimestampMigrationError
        from glassbox.store.repository import DriftBaselineConflictError

        if arguments.drift_command is None and not arguments.report_agent:
            print("glassbox: unable to run drift command", file=sys.stderr)
            return 2
        try:
            selected_policy = getattr(arguments, "baseline_policy", None) or arguments.policy
            policy = load_policy(selected_policy or default_policy_path())
            database_path = Path(arguments.database)
            if arguments.drift_command == "baseline":
                created_at = datetime.now(UTC)
                start = _timestamp(arguments.start, "baseline_start")
                end = _timestamp(arguments.end, "baseline_end")
                if not start < end <= created_at:
                    raise DriftPolicyError("baseline requires start < end <= created_at")
                if end > created_at - policy.recent_duration:
                    print(
                        "glassbox: warning: baseline overlaps the recent window; "
                        "this can dilute drift sensitivity",
                        file=sys.stderr,
                    )
                baseline = create_baseline(
                    database_path,
                    arguments.baseline_agent,
                    policy,
                    supersede=arguments.supersede_baseline,
                    clock=lambda: created_at,
                    baseline_start=start,
                    baseline_end=end,
                )
                payload: dict[str, object] = {
                    "baseline_id": baseline.baseline_id,
                    "agent_name": baseline.agent_name,
                    "policy_version": baseline.policy_version,
                    "policy_hash": baseline.policy_hash,
                    "baseline_window": {
                        "start": baseline.baseline_start.isoformat(),
                        "end": baseline.baseline_end.isoformat(),
                    },
                    "created_at": baseline.created_at.isoformat(),
                    "supersedes_baseline_id": baseline.supersedes_baseline_id,
                }
            else:
                drift_report = run_drift_report(
                    database_path,
                    arguments.report_agent,
                    policy,
                    clock=lambda: datetime.now(UTC),
                    persist=True,
                )
                payload = drift_report.to_dict()
                if (
                    drift_report.status == "drift_detected"
                    and drift_report.persisted_run_id is not None
                ):
                    delivery_payload: dict[str, object] = {
                        "status": "failed", "reason": "delivery_unavailable", "delivery_id": None,
                    }
                    try:
                        from time import sleep

                        from glassbox.eval.discord import deliver_drift_alert, recover_drift_alerts
                        from glassbox.eval.discord_config import load_discord_config

                        discord_config = load_discord_config(
                            Path(__file__).resolve().parents[1], os.environ
                        )
                        delivery_database = Database.open(database_path)
                        try:
                            delivery_repository = Repository(delivery_database)
                            recover_drift_alerts(
                                delivery_repository, drift_report, discord_config,
                                clock=lambda: datetime.now(UTC), sleep=sleep,
                            )
                            outcome = deliver_drift_alert(
                                delivery_repository,
                                drift_report,
                                drift_report.persisted_run_id,
                                discord_config,
                                clock=lambda: datetime.now(UTC),
                                sleep=sleep,
                            )
                        finally:
                            delivery_database.close()
                        delivery_payload = {
                            "status": outcome.status,
                            "reason": outcome.reason,
                            "delivery_id": outcome.delivery_id,
                        }
                    except Exception:
                        # Optional delivery, including imports and cleanup, cannot
                        # invalidate the persisted report or expose exception details.
                        pass
                    payload["discord_delivery"] = delivery_payload
        except DriftPolicyError as error:
            message = str(error)
            if re.fullmatch(
                r"(?:confidence|decision_type|trace_latency_ms|trace_cost_usd) "
                r"baseline has [0-9]+ samples; requires [0-9]+", message
            ) or message in {
                "baseline_start must be a UTC timestamp ending in Z",
                "baseline_end must be a UTC timestamp ending in Z",
                "baseline_start is invalid", "baseline_end is invalid",
                "baseline requires start < end <= created_at",
            }:
                print(f"glassbox: {message}", file=sys.stderr)
            else:
                print("glassbox: unable to run drift command", file=sys.stderr)
            return 2
        except (
            DriftBaselineConflictError,
            ReadOnlyDatabaseError,
            TimestampMigrationError,
            OverflowError,
            OSError,
            sqlite3.Error,
            ValueError,
            KeyError,
            TypeError,
        ):
            print("glassbox: unable to run drift command", file=sys.stderr)
            return 2
        print(json.dumps(payload, sort_keys=True, separators=(",", ":")))
        return 0

    if arguments.command == "eval":
        try:
            evaluation = run_suite(Path(arguments.suite))
        except (OSError, ValueError) as exc:
            print(f"glassbox: unable to evaluate suite: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(evaluation, sort_keys=True, separators=(",", ":")))
        return 0 if evaluation["gates"]["passed"] else 1

    if arguments.command == "serve":
        try:
            run_server(host=arguments.host, port=arguments.port)
        except ValueError as exc:
            print(f"glassbox: unable to start server: {exc}", file=sys.stderr)
            return 2
        return 0

    if arguments.command == "export":
        try:
            card = ReadService(Path(arguments.database)).decision_card(arguments.decision)
            if card is None:
                print("glassbox: decision not found", file=sys.stderr)
                return 1
            html = render_decision_export(card, arguments.live_base_url)
            write_decision_export(Path(arguments.output), html, overwrite=arguments.overwrite)
        except (ExportError, ReadOnlyDatabaseError, OSError):
            print("glassbox: unable to export decision", file=sys.stderr)
            return 2
        return 0

    if arguments.command == "dashboard":
        from glassbox.dashboard import (
            DashboardError,
            build_dashboard,
            render_dashboard,
            write_dashboard,
        )

        def resolve_dashboard_path(path: Path) -> Path:
            try:
                return path.resolve()
            except RuntimeError:
                raise DashboardError("unable to resolve dashboard path") from None

        try:
            database_path = Path(arguments.database)
            output_path = Path(arguments.output)
            resolved_output = resolve_dashboard_path(output_path)
            for source in (database_path.absolute(), resolve_dashboard_path(database_path)):
                for suffix in ("", "-wal", "-shm", "-journal"):
                    protected = Path(str(source) + suffix)
                    if resolved_output == resolve_dashboard_path(protected) or (
                        output_path.exists() and protected.exists()
                        and output_path.samefile(protected)
                    ):
                        raise DashboardError("output targets the source database")
            view = build_dashboard(database_path, clock=lambda: datetime.now(UTC))
            write_dashboard(
                output_path, render_dashboard(view), overwrite=arguments.overwrite
            )
        except (DashboardError, ReadOnlyDatabaseError, OSError, sqlite3.Error, ValueError):
            print("glassbox: unable to generate dashboard", file=sys.stderr)
            return 2
        return 0

    if arguments.command == "judge":
        if arguments.report is not None or arguments.policy is not None:
            parser.error("judge --report and --policy require verify-report")
        if arguments.since is None:
            parser.error("judge requires --since")

        # Imported here, not at module scope, so `serve`/`export`/`eval` never
        # trigger loading the judge stack's optional dependency (`dotenv`).
        from glassbox.eval.judge import build_judge_cohort, run_judge
        from glassbox.eval.judge_config import JudgeConfigError, load_judge_config
        from glassbox.store.database import TimestampMigrationError

        database_path = Path(arguments.database)
        project_root = arguments.config_root
        if project_root is None:
            candidate = Path(__file__).resolve().parents[1]
            try:
                project_metadata = tomllib.loads((candidate / "pyproject.toml").read_text())
                if project_metadata.get("project", {}).get("name") == "glassbox":
                    project_root = candidate
            except (OSError, ValueError, AttributeError):
                pass
        elif not project_root.is_absolute() or not project_root.is_dir():
            print("glassbox: unable to configure judge: invalid config root", file=sys.stderr)
            return 2
        try:
            config = load_judge_config(project_root, os.environ)
        except JudgeConfigError as exc:
            print(f"glassbox: unable to configure judge: {exc}", file=sys.stderr)
            return 2

        cohort = build_judge_cohort(config)
        # Computed once and reused for both the preflight disclosure query
        # below and the run_judge() call at the bottom of this branch, so
        # what is disclosed for consent and what is actually judged use an
        # identical cutoff -- computing it independently in each place could
        # let a decision written between the two calls appear in one but not
        # the other.
        decided_since = datetime.now(UTC) - arguments.since

        # A missing or invalid --database path must fail loudly here, before
        # any candidate is counted or run_judge() ever opens it for writing --
        # never silently fabricate an empty database (that would defeat the
        # whole point of this preflight check). The file-existence check is
        # deliberately separate from opening it (mirrors `_read_trace_tree`
        # above): once the file is confirmed to exist, `Database.open()` --
        # not `open_read_only()` -- is used for the preflight read too, so a
        # legitimate not-yet-upgraded P2 (or older) database still upgrades
        # on this, its first, `glassbox judge` invocation. `open_read_only()`
        # only accepts the database's exact current schema fingerprint and
        # has no upgrade logic, so using it here would reject every
        # legitimate un-upgraded database as "unsupported schema".
        if not database_path.is_file():
            print(
                f"glassbox: unable to read judge candidates: Glassbox database does not "
                f"exist: {database_path}",
                file=sys.stderr,
            )
            return 2

        try:
            preflight_database = Database.open(database_path)
        except (OSError, sqlite3.Error, TimestampMigrationError) as exc:
            print(f"glassbox: unable to read judge candidates: {exc}", file=sys.stderr)
            return 2

        try:
            candidates = Repository(preflight_database).judge_candidates(cohort, decided_since)
        except (OSError, sqlite3.Error) as exc:
            print(f"glassbox: unable to read judge candidates: {exc}", file=sys.stderr)
            return 2
        finally:
            preflight_database.close()

        backlog_count = sum(1 for candidate in candidates if candidate.calibration_backlog)
        recent_count = sum(1 for candidate in candidates if candidate.recent_gated)
        self_judge_unverified_count = sum(1 for candidate in candidates if not candidate.llm_models)
        deduplicated_total = len(candidates)
        send_count = (
            deduplicated_total
            if arguments.max_cases is None
            else min(deduplicated_total, arguments.max_cases)
        )
        print(
            "glassbox: judge preflight disclosure -- "
            f"provider={config.provider} model={config.model} base_url={config.base_url} "
            f"calibration_backlog_count={backlog_count} recent_gated_count={recent_count} "
            f"deduplicated_total={deduplicated_total} send_count={send_count} "
            f"self_judge_unverified_count={self_judge_unverified_count}",
            file=sys.stderr,
        )

        if config.is_remote and not arguments.confirm_egress:
            print(
                "glassbox: remote judge provider requires --confirm-egress before any "
                "decision data leaves this machine; no request was sent",
                file=sys.stderr,
            )
            return 2

        try:
            report = run_judge(
                database_path,
                config,
                decided_since,
                arguments.max_cases,
                arguments.allow_self_judge,
            )
        except Exception as exc:
            # An operational crash here (a missing optional provider-SDK
            # extra, a provider-SDK constructor error, a SQLite error during
            # persistence, ...) must never exit 1 -- that exit code is
            # reserved for an eligible *calibrated gate* failure (see the
            # `report.status == "failed"` branch below). Left uncaught,
            # Python's default exit code for an uncaught exception is also 1,
            # which a CI pipeline using --require-calibrated could misread as
            # a real quality-gate failure instead of an operational error.
            print(f"glassbox: judge run failed: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(report.to_dict(), sort_keys=True, separators=(",", ":")))
        if report.status == "failed":
            return 1
        if report.status == "uncalibrated" and arguments.require_calibrated:
            return 1
        return 0

    database_path = Path(arguments.database)
    try:
        trace_tree = _read_trace_tree(database_path, arguments.trace_id)
    except FileNotFoundError:
        print(f"glassbox: database does not exist: {database_path}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"glassbox: unable to read database: {exc}", file=sys.stderr)
        return 2

    if trace_tree is None:
        print(f"glassbox: trace not found: {arguments.trace_id}", file=sys.stderr)
        return 1

    print(json.dumps(_trace_tree_payload(trace_tree), sort_keys=True, separators=(",", ":")))
    return 0


def _parse_duration(text: str) -> timedelta:
    """Parse a positive whole-number duration of the form ``<N>m``, ``<N>h``, or ``<N>d``."""
    match = _DURATION_PATTERN.fullmatch(text)
    if match is None:
        raise argparse.ArgumentTypeError(
            f"invalid duration {text!r}; expected a positive whole number followed by "
            "'m', 'h', or 'd' (e.g. '30m', '12h', '7d')"
        )
    amount = int(match.group(1))
    unit = match.group(2)
    if unit == "m":
        return timedelta(minutes=amount)
    if unit == "h":
        return timedelta(hours=amount)
    return timedelta(days=amount)


def _parse_max_cases(text: str) -> int:
    """Parse ``--max-cases`` as a positive integer."""
    try:
        value = int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid --max-cases value: {text!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("--max-cases must be a positive integer")
    return value


def _safe_disclosure_value(value: str) -> str:
    """Keep configured labels on one stderr line even with control characters."""
    return re.sub(r"[\x00-\x1f\x7f]+", "?", value)


def _read_trace_tree(database_path: Path, trace_id: str) -> TraceTree | None:
    """Read a trace through the existing repository without mutating its SQLite file."""
    from glassbox.store import Database, Repository
    if not database_path.is_file():
        raise FileNotFoundError(database_path)
    # immutable=1 would make SQLite skip the WAL file entirely, hiding any
    # trace committed but not yet checkpointed by a still-running writer.
    connection = sqlite3.connect(f"{database_path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return Repository(Database(connection)).trace_tree(trace_id)
    finally:
        connection.close()


def _trace_tree_payload(trace_tree: TraceTree) -> dict[str, Any]:
    """Convert typed repository records into the public, deterministic JSON shape."""
    return {
        "trace": trace_tree.trace.model_dump(mode="json", exclude_none=True),
        "spans": [span.model_dump(mode="json", exclude_none=True) for span in trace_tree.spans],
        "decisions": [
            {
                "decision": stored.event.model_dump(mode="json", exclude_none=True),
                "evidence": [
                    evidence.model_dump(mode="json", exclude_none=True)
                    for evidence in stored.evidence
                ],
            }
            for stored in trace_tree.decisions
        ],
    }


if __name__ == "__main__":
    raise SystemExit(main())
