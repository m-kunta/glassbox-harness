# Glassbox Work Queue

This is the living project backlog. Refine an item when new evidence changes its scope; do not mark it complete without a test, artifact, or documented decision.

## P0 — Trace foundation

### P0.1 — Package and event contracts

- [x] Establish Python package metadata, quality tooling, and import-boundary checks.
- [x] Define dependency-neutral canonical trace, span, decision, and evidence events.

### P0.2 — SQLite event store

- [x] Create the complete forward-compatible SQLite schema and first migration.
- [x] Enforce WAL, foreign keys, busy timeout, UTC timestamps, and deletion restrictions.
- [x] Implement typed repository writes and trace-tree reads.
- [x] Add a rebuild migration for databases created before strict UTC RFC3339 storage validation.

### P0.3 — Redaction and content-addressed blobs

- [x] Implement content-addressed, deduplicated blob persistence.
- [x] Prove the redact-before-hash sequence is correct in isolation (`Redactor.apply` then `BlobStore.put`).
- [x] Wire opt-in blob capture into tracing: `span(prompt=..., completion=...)` stores redacted model content and emits `prompt_ref`/`completion_ref`; `capture_input(...)` stores explicit redacted trace input and emits `input_ref` on trace completion. Both operations are fail-open.

### P0.4 — Bounded fail-open collector

- [x] Implement a bounded drop-newest, fail-open collector.
- [x] Expose dropped-event metrics, partial-trace state, flush, and shutdown.

### P0.5 — Public tracing SDK

- [x] Implement sync and async `@trace` with context propagation.
- [x] Implement spans, explicit decision contexts, evidence ownership, and structured citations.
- [x] Verify `GLASSBOX_ENABLED=0` produces zero writes.
- [x] Verify instrumentation failures never change agent returns or exceptions.

### P0.6 — Agent integration and trace inspection

- [x] Integrate one replenishment-agent execution path.
- [x] Produce a redacted sample trace tree.
- [x] Add the read-only CLI trace inspection command.
- [x] Verify the replenishment agent's no-Glassbox fallback by executing a representative `TriageAgent.run` in an environment without Glassbox installed.

### P0.7 — Acceptance gate and approval

- [x] Run the P0 overhead benchmark.
- [x] Write the P0 ergonomics report.
- [x] P0 validation results are recorded; P1 approved on 2026-08-30.

## P1 — Deterministic evaluation

### P1.1 — Evaluation contracts and integration

- [x] Refine P1 into a test-driven implementation plan after the P0 SDK review.
- [x] Add typed golden cases and the `EvaluationTarget` protocol.
- [x] Add the replenishment evaluation adapter under `integrations/`.
- [x] Revisit the real replenishment agent's decision, evidence, citation, and alternatives mapping after the P1 seed suite establishes end-to-end behavior; refine the domain semantics from observed evaluation results rather than adding an evaluation-only shadow model.

### P1.2 — Deterministic checks and metrics

- [x] Build deterministic schema, evidence, citation, and alternatives assertions.
- [x] Add weighted-kappa agreement and operational metrics.

### P1.3 — Golden suite and CI gate

- [x] Create the 40-case balanced golden set.
- [x] Implement suite gates and CI-compatible exit codes.
- [x] Sanity-check the source-specification `urgency_agreement >= 0.6` gate against the completed 40-case suite using the approved linear weighted-kappa calculation; the scripted suite observed `1.0`, so the `0.6` threshold remains unchanged pending live-provider calibration.
- [x] Add a non-blocking live-provider smoke mode that reuses the scripted suite contract and cases; keep it outside the deterministic CI gate until its credentials, cost controls, and nondeterminism policy are approved.
- [x] During P1.3 authoring, inspect the initial do-nothing cases for evidence or alternatives added only to satisfy the uniform evaluation floor; strengthen real-agent reasoning requirements if padding appears, without category exemptions.

## P2 — Decision Cards and feedback

### P2.1 — Security baseline and plan

- [x] Verify loopback port binding before implementation (both `127.0.0.1` and `::1` bound successfully on 2026-09-06).
- [x] Refine P2 into a security- and usability-tested implementation plan (approved design: `docs/superpowers/specs/2026-09-03-glassbox-p2-security-design.md`; implementation plan: `docs/superpowers/plans/2026-09-04-glassbox-p2-security-baseline.md`).

### P2.2 — Read experience

- [x] Build queue, Decision Card, and trace-view models and templates.
- [x] Repair the trace-template syntax error, validate malformed queue query parameters as HTTP 400 responses, and add the missing seeded HTTP route and override-status cross-layer regression tests before treating P2.2 as fully verified.

### P2.3 — Feedback workflow

- [x] Add secure synchronous, append-only, idempotent feedback.

### P2.4 — Export and usability gate

- [x] Add safe read-only static exports.
- [ ] Run the structured planner usability test.

### P2.5 — Operational overrides

- [x] Add the operational override workflow: planner accept/modify/reject actions write `overrides`, exercising P2.2's existing head/inconsistency display for the first time.

## P3 — LLM evaluation

- [x] Implement judge calibration against human labels and enforce agreement thresholds; actual calibration remains dependent on real labeled decisions and judge results.
- [x] Add policy-governed drift monitoring with immutable baselines, CLI audit snapshots, and a read-only local report.
- [x] Add a bounded synthetic replenishment-agent telemetry runner in the agent repository (commit `af657c6`); its scripted-provider traces are prototype evidence only.
- [x] Decide on recurring synthetic telemetry runs: not needed (2026-12-13). Demo data is generated on demand with the bounded runner, so no schedule, retention, or stop controls are built.
- [ ] If non-synthetic agent runs become a requirement, design and verify collector initialization in the normal replenishment-agent execution path; the existing synthetic runner and evaluation integrations do not establish that normal runs persist traces.
- [x] Add explicit cost ingestion; preserve null costs as missing observations. `trace_cost_usd` remains disabled until a versioned policy enables it and a new baseline is created.
- [ ] Enable optional `trace_latency_ms` monitoring for an agent only after verifying trace cadence supports the 200-trace baseline and 100-trace recent sample floors; create a new policy-hash baseline.
- [x] Add offline counterfactual prompt providers with explicit egress consent and auditable reports.
- [x] Give counterfactual setup errors actionable, safe distinctions for invalid provider configuration and missing egress confirmation instead of the shared generic failure.
- [x] Add opt-in live decision-time shadow execution for approved counterfactual prompts, preserving fail-open production behaviour and bounded cost/latency.
- [x] Add Discord notification delivery for operational alerts.
- [x] Add opt-in macOS daily drift scheduling with explicit install, status, replacement, and removal commands.
- [x] Add CI gating once monitoring has an approved operational policy.
- [ ] Record and periodically refresh an operator-generated judge gate report on the protected base branch.
- [x] Resolve the judge CLI `.env` scope discrepancy: use the identified Glassbox checkout root, an explicitly selected absolute configuration directory, or process environment only for installed deployments; never implicitly read the working directory.

## P4 — Outcome reconciliation

- [x] Implement outcome ingestion and deferred-truth reconciliation.

## P5 — Dashboard and operations

- [x] Add dashboard generation.
- [x] Wire CI workflow automation.
- [x] Run pytest, Ruff, mypy, and import-contract checks in an independent GitHub Actions code-quality workflow; evidence gates remain separate.
- [ ] Record and periodically refresh an operator-reviewed drift gate report on the protected base branch.
- [x] Review the two tracked `.superpowers/sdd/discord-final-*-report.md` scratch reports and remove them from version control; their operational limits are recorded in the README.
- [ ] Fix timestamp constraints that reject values in the last half millisecond of a day on some SQLite builds (`date()` rounds into the next day); this fails two tests in the macOS code-quality workflow and needs a schema migration.

## Demand-triggered backlog

- [ ] Revisit OTLP runtime export, Parquet retention, and blob garbage collection only when measured demand justifies them.

## Decision log

Record approved scope changes before implementation changes them. Each entry must include date, rationale, affected phase, and approver.

| Date | Decision / scope change | Rationale | Affected phase | Approver |
| --- | --- | --- | --- | --- |
| 2026-08-22 | `EvidenceEvent.evidence_id` is a caller-defined string, unique within its owning `decision_id` (composite key), not a ULID. The spec's "ULIDs for all IDs" applies to system-generated identifiers (`trace_id`, `span_id`, `decision_id`, `override_id`, `outcome_id`, `eval_run_id`) only. | §5's own evidence table already scopes uniqueness "within its decision" — meaningless for a globally-unique ULID. §6's SDK example (`evidence_id="inventory_position"` reused literally in `rationale_citations`) only works ergonomically as a caller-chosen key, not a generated ID the caller would have to capture and thread through. | P0.1, P0.2 | Mohith Kunta |
| 2026-08-28 | `evidence` table's composite key is `(decision_id, evidence_id, field_name)`, not `(decision_id, evidence_id)`. Widened in both `001_initial.sql` and `000_pre_strict_initial.sql` (the two have never differed on anything but timestamp-check strictness, and no external database has ever depended on the narrower key). | `gb.evidence(evidence_id=..., fields={...})` — §6's own canonical example — emits one row per field under one shared `evidence_id`. The 2-column key made every field after the first collide on insert and get silently dropped by the fail-open collector. `evidence_id` is a citation-group key (multiple fields cited together), not a single-row key. | P0.2 | Mohith Kunta |
| 2026-08-30 | P1 is approved. Its first adapter calls the real replenishment agent through a generic `EvaluationTarget` boundary, with a scripted provider for the deterministic gate. P1 also adds minimal real-agent decision/evidence instrumentation so assertions inspect persisted Glassbox data; its domain mapping will be revisited after the seed suite. A live-provider smoke mode is deferred and must reuse that boundary and golden cases. | Exercises real agent orchestration without network, credential, cost, or model-variance dependencies; avoids an evaluation-only shadow decision model while preserving a later domain-semantics refinement. | P1 | Mohith Kunta |
| 2026-08-30 | The independently versioned replenishment agent owns its `integrations/replenishment_triage.py` adapter, `goldens/replenishment_triage/` directory, suite manifest, and real-agent scripted-provider integration tests. Glassbox owns only generic evaluation contracts, runner, metrics, CLI, and fake-target tests. The agent declares Glassbox in a dedicated evaluation extra, not its production dependency set. | §9 expressly permits agent-owned adapters when their import path resolves in the evaluation environment. This preserves the existing optional `agent → glassbox` dependency direction and keeps each self-contained virtualenv free of hidden path manipulation. | P1 | Mohith Kunta |
| 2026-08-30 | All four P1 deterministic assertions apply uniformly to every case category, including do-nothing cases. A no-action decision still requires at least three evidence items and at least one considered-and-rejected alternative. | §2 says evidence is first-class and “No evidence → unexplainable → fails eval,” without an action-based exception. A weak no-action decision risks silently missing an exception; any resulting evidentiary padding is an agent-reasoning defect to investigate, not grounds for an evaluation exemption. | P1 | Mohith Kunta |
| 2026-08-30 | Urgency agreement uses linear weighted kappa over the ordered real-agent SLA scale `LOW < MEDIUM < HIGH < CRITICAL`. The source-specification `urgency_agreement >= 0.6` threshold remains unchanged until it is checked against completed 40-case linear-kappa results. | Adjacent priority tiers have distinct operational response windows, so their misses must remain visible; quadratic weighting would disproportionately forgive systematic adjacent-tier SLA failures. | P1 | Mohith Kunta |
| 2026-08-31 | The generic `glassbox.eval` runner does not create traces or collectors. Each agent-owned `EvaluationTarget` creates an isolated per-case trace/collector, flushes it, reads its persisted decision data, and returns a generic `DecisionResult`. | The approved `eval-dependencies` import boundary forbids `sdk` and `collector` imports, so a runner-owned tracing lifecycle would contradict the architecture. This preserves both isolation and the dependency rule. | P1 | Mohith Kunta |
| 2026-09-15 | P1's live-provider smoke mode is an agent-owned, explicitly opted-in, five-case profile using the replenishment agent's existing provider/model configuration and credentials. It reports results and operational metrics, but remains outside `glassbox eval` and all CI gates. | A fixed representative profile bounds spend and makes coverage reviewable; reusing agent configuration prevents Glassbox from owning provider SDKs or secrets. Live nondeterministic behavior is diagnostic evidence, not deterministic merge policy. | P1.3 | Mohith Kunta |
| 2026-09-20 | P1's replenishment adapter reassembles persisted evidence fields by caller-defined `evidence_id` before evaluation, and the replenishment agent records provider-produced alternatives rather than priority-tier templates. All golden fixtures now explicitly supply their scripted alternatives; the four do-nothing cases each name a distinct, fact-based rejected escalation. | Storage represents an evidence citation group as multiple field rows, while `EvidenceRecord` and the uniform P1 evidence floor operate on citation groups. A tier template allowed alternatives to satisfy the gate without showing case-specific reasoning; preserving the agent result avoids an evaluation-only shadow model and lets a missing alternative fail evaluation visibly. | P1.1, P1.3 | Mohith Kunta |
| 2026-09-08 | Feedback (P2.3) is a separate append-only ledger from `overrides`; the source specification's original “feedback POST writes overrides” behavior is superseded. `overrides` remains retained for the scheduled P2.5 operational accept/modify/reject workflow. | P3 human-label calibration needs an assessment schema (`agree`/`disagree`/`uncertain`, optionally corrected recommendation), not the operational-action schema (`accepted`/`modified`/`rejected`). Retaining `overrides` preserves the ratified core data model and P2.2's existing head/inconsistency reads until an operational writer is added. | P2.3, P2.5, P3 | Mohith Kunta |
| 2026-09-27 | P3a's `glassbox judge` CLI command owns the entire egress preflight/consent flow (disclosure of provider, model, base URL, and candidate counts; refusing an unconfirmed remote provider with exit `2` before any network call) itself, calling `Repository.judge_candidates()` a second time for the disclosure counts rather than having `run_judge()` expose a count-only mode. `glassbox.web` gained a new, judge-scoped import-linter restriction (`web-dependencies` now also forbids `glassbox.eval.judge` specifically, not all of `glassbox.eval`), since `sdk-dependencies` and `collector-dependencies` already forbade their source modules from all of `glassbox.eval` (a superset). | `run_judge()` isolates judge orchestration and must stay unaware of CLI argument parsing or console output; duplicating one cheap local SQLite read in the CLI is preferable to adding a parallel counting-only code path to the orchestration function it must remain the single entry point for. Scoping the new web restriction to `glassbox.eval.judge` (rather than widening it to all of `glassbox.eval`, as the other two contracts already do) preserves room for `glassbox.web` to import other `glassbox.eval` submodules later without a design change. | P3a | Mohith Kunta |
| 2026-09-28 | External review of the merged P3a judge (commit `c94e640`) found and fixed four bugs: the `dev` extra was missing `python-dotenv`, which `judge_config.py` imports unconditionally, breaking `pip install -e ".[dev]"` for judge test collection; `_resolve_cited_evidence()` collapsed a multi-field evidence citation group down to one field via a naive `{evidence_id: item}` dict; `_combine_calibration_pairs()` could report a stale pre-persist score for a decision re-judged via `--since` after it had already left the calibration backlog; and `run_judge()` never closed its own `Database` connection. `Repository.judge_calibration_pairs()` gained an optional `exclude_decision_ids` keyword filter (its return shape is otherwise unchanged -- still bare `(human_score, judge_score)` pairs, no decision identity) so `run_judge()` can exclude every decision it itself judged successfully this run before combining historical pairs with this run's fresh in-memory outcomes. | `python-dotenv` is a hard import-time dependency of the judge config module, not an optional provider SDK, so it belongs in `dev` alongside the other judge extras. Evidence grouping and calibration-pair freshness were both silent-correctness bugs with no visible error, exactly the kind the P3a design's evidentiary and calibration guarantees exist to prevent. Fixing the stale-score gap correctly requires *excluding* a decision's stale historical pair, which a query-time filter accomplishes without widening `judge_calibration_pairs`'s return shape to expose per-pair decision identity elsewhere. | P3a | Mohith Kunta |
