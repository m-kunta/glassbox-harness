# Prototype Telemetry Sequence Implementation Plan

Status: implemented in the replenishment-agent repository at commit `af657c6`.
The bounded runner is not scheduled; recurring execution remains separate work.

**Goal:** Run a bounded, deterministic replenishment-agent sequence and persist verifiably synthetic Glassbox traces.

**Architecture:** An explicit runner in the replenishment-agent repository constructs isolated sample scenarios, replaces both module-local provider factories, and executes the traced agent sequentially into a new prototype database. Tests check persisted results and forbid side effects. This repository retains the design and plan; the runner and its tests belong to the agent repository.

**Tech stack:** Python 3.11, pytest, SQLite, Glassbox SDK, deterministic local provider, POSIX file locking.

## Constraints

- Use `env="dev"`, agent `replenishment-triage-synthetic`; never present results as operational evidence.
- At most three scenarios, ten distinct exceptions each; one scenario is one `TriageAgent.run` call.
- No network, provider spending, alerts, webhook, override approval, or operational output writes.
- Require a new destination database and a nonblocking exclusive lock beside it; fail on reuse or overlap.
- Stop on first failure, including failed batches, failed flush, or wrong persisted trace/decision counts.
- The initial run is manual and bounded; do not install recurring scheduling.

## Task 1: Local deterministic agent execution

In the replenishment-agent repository, add `scripts/run_prototype_telemetry.py` and `tests/test_prototype_telemetry.py`. Use the agent's existing golden-case fixtures and `EnrichedExceptionSchema` to build ten distinct exceptions per scenario. Implement deterministic provider responses accepted by both batch processing and pattern analysis; replace `src.agent.batch_processor.get_provider` and `src.agent.pattern_analyzer.get_provider` before constructing `TriageAgent`. Set `config.agent.phantom_webhook_enabled = False` and `config.agent.phantom_webhook_url = ""`.

Write tests first that fail unless both provider factories are replaced, webhook settings are cleared despite a configured URL, three scenarios run in order, and external network calls are rejected. Execute the real `TriageAgent.run` rather than `run_triage_pipeline`, and use isolated temporary dependencies. Run `.venv/bin/python -m pytest tests/test_prototype_telemetry.py -q` in the agent repository. Require success before the persistence task.

## Task 2: Isolated persistence and fail-closed verification

Extend the runner and its tests. Require `--database` and accept `--scenarios` in the range 1–3. Take an exclusive `fcntl.flock` lock in nonblocking mode on a stable sibling lock file before checking for or creating the database. Refuse an existing destination, retain the lock file, and close the lock on every path. Initialize Glassbox with the synthetic agent name and `dev` environment; reject missing or disabled tracing.

For each scenario, check `run_result.statistics.batches_failed == 0`, flush successfully, and query persisted counts before starting the next scenario: the increments must be exactly one trace and ten decisions belonging to that trace. Stop on collector errors, unexpected counts, or exceptions. Ensure collector shutdown and database close in `finally`; return a nonzero code and a sanitized error category without raw input or exception messages. Tests cover overlapping locks, an existing database, disabled tracing, failed batches, flush failures, missing decisions, cleanup, and no subsequent scenario after a failure.

Run `.venv/bin/python -m pytest tests/test_prototype_telemetry.py -q`, then the existing agent tracing integration tests. Inspect a newly generated temporary database read-only and verify cohort, environment, trace counts, and decision counts. Confirm the agent's operational databases and output files were not touched.

## Task 3: Prototype drift boundary and documentation

Add a regression test demonstrating that the small prototype sequence cannot meet the `drift_v2` baseline floor and that a synthetic-cohort report is rejected by the checked-in operational gate policy. Use isolated test databases and temporary files. Document the explicit invocation, lock and rerun behavior, no-network guarantee, synthetic provenance, and expected insufficient-data result in the agent README. Do not change the real-telemetry or planner-usability TODO entries.

Run the focused runner and drift-gate tests in their respective repositories and review the final changes against the design before committing. Obtain the required filesystem authorization before modifying the agent repository; it lies outside the current writable workspace.
