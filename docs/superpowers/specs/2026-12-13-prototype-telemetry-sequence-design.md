# Prototype replenishment telemetry sequence

Status: approved and implemented in the replenishment-agent repository at commit `af657c6`. Recurring scheduling is not needed; demo data is generated on demand.

## Goal and provenance

Exercise the actual replenishment triage entry point and Glassbox using sample
exceptions. All traces, databases, and reports are synthetic prototype evidence;
they are not operational observations or planner usability evidence. Keep the
operational telemetry and P2.4 prerequisites open.

Initialize Glassbox with its supported `dev` environment and the distinct agent
name `replenishment-triage-synthetic`. The current checked-in drift gate expects
`replenishment-triage`, so it rejects an honestly labelled synthetic report.
This cohort check is a safeguard against accidental mixing, not proof of data
origin or a substitute for operator review. Never promote synthetic reports to
operational CI evidence.

## Bounded local sequence

Place the runner in the agent repository alongside `scripts/run_live_eval_smoke.py`.
A scenario is one invocation of `TriageAgent.run` with a deterministic set of
ten distinct sample exceptions; run at most three scenarios per invocation,
sequentially. Include stable inputs and a deliberately altered confidence
scenario, but do not claim that it demonstrates drift detection. Tag scenarios
in the runner's local summary; do not embed raw exceptions or credentials in it.

Require an explicit destination for a new, clearly named prototype database.
Refuse an existing database rather than append on rerun. Acquire a nonblocking
exclusive file lock beside the database for the entire invocation, and reject
overlap before creating the database or running the agent. Release the lock on
every exit; retain the lock file so unlinking it cannot undermine locking.

Run the real traced entry point directly, not the full pipeline: the latter
auto-approves overrides and writes normal operational outputs. Replace the
module-local `get_provider` references in both `src.agent.batch_processor` and
`src.agent.pattern_analyzer` with deterministic local provider implementations
covering both calls, and force `phantom_webhook_enabled` off and its URL empty
even if the shell contains a webhook. Use isolated temporary files and stores for
remaining agent dependencies. No provider, webhook, alert, or other network call
is permitted; no real overrides, actions, or output files may be modified.

Before executing, verify Glassbox is importable and tracing is actually enabled.
After each scenario flush the collector and independently verify one new trace
and the expected ten decisions in the dedicated database; also require
`batches_failed == 0`. Treat a flush timeout, collector error, missing trace,
missing decision, or failed batch as failure: stop before the next scenario and
return nonzero. Always flush and close the collector and its database on exit.
Configure or intercept agent logging so errors and summaries cannot print raw
exception data, provider responses, environment values, or credentials.

This first sequence has no recurring schedule and no external model spending.
An unattended scheduler or live provider needs separate review of cadence,
cost controls, credentials, data egress, and stop controls.

Decision (2026-12-13): no recurring schedule is needed. To look at demo data,
run the runner with a new `--database` path, then start `glassbox serve` with
`GLASSBOX_DATABASE` set to that path. The decision queue and decision cards show
the synthetic records; drift reports `insufficient_data`.

## Drift interpretation and verification

The shipped `drift_v2` policy requires 500 baseline and 200 recent decisions;
this bounded sequence cannot meet those floors. Expect `insufficient_data` (or
baseline creation to refuse for insufficient samples), and verify that outcome.
The enabled decision signals are confidence and decision type; the agent's
decision type is always `triage`, and urgency changes alone cannot produce drift.
A future larger synthetic drift experiment must explicitly account for the
seven-day recent window and baseline/recent overlap. Scripted provider latency
does not calibrate production latency thresholds.

Tests verify sequential execution, overlap rejection, refusal to reuse a database,
failure and cleanup paths, batch failures, missing persistence and disabled
tracing, exact trace/decision counts, both provider replacement points, forced
webhook disablement, safe logging, isolation, and no network activity. Inspect
the resulting database read-only for synthetic cohort and decision provenance;
verify a synthetic report is rejected by the current operational gate policy.
