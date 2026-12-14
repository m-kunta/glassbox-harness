from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from time import perf_counter

import pytest

import glassbox as gb
from glassbox.collector import Collector
from glassbox.events import DecisionEvent, EvidenceEvent, SpanEvent, TraceEvent
from glassbox.sdk.config import reset_for_testing
from glassbox.sdk.context import TraceState
from glassbox.store import Database, Repository
from glassbox.store.blobs import BlobStore


class RecordingCollector:
    def __init__(self) -> None:
        self.events: list[object] = []

    def emit(self, event: object) -> bool:
        self.events.append(event)
        return True

    def flush(self, timeout: float | None = None) -> bool:
        del timeout
        return True

    def shutdown(self, timeout: float | None = None) -> bool:
        del timeout
        return True


@pytest.fixture(autouse=True)
def configured_collector(monkeypatch: pytest.MonkeyPatch) -> Iterator[RecordingCollector]:
    monkeypatch.delenv("GLASSBOX_ENABLED", raising=False)
    collector = RecordingCollector()
    gb.init(agent="triage", version="test", env="dev", collector=collector)
    yield collector
    reset_for_testing()


def test_nested_sync_traces_share_one_trace_and_spans_keep_parentage(
    configured_collector: RecordingCollector,
) -> None:
    @gb.trace
    def child() -> str:
        with gb.span("child", kind="compute"):
            return "child-result"

    @gb.trace
    def parent() -> str:
        with gb.span("parent", kind="compute"):
            return child()

    assert parent() == "child-result"

    traces = [event for event in configured_collector.events if isinstance(event, TraceEvent)]
    spans = [event for event in configured_collector.events if isinstance(event, SpanEvent)]
    assert len(traces) == 2
    assert traces[0].trace_id == traces[1].trace_id
    assert traces[0].ended_at is None
    assert traces[1].ended_at is not None
    assert [span.name for span in spans] == ["parent", "child"]
    assert spans[1].parent_span_id == spans[0].span_id
    assert all(span.trace_id == traces[0].trace_id for span in spans)


def test_llm_span_redacts_and_captures_prompt_and_completion_content(
    configured_collector: RecordingCollector, tmp_path: Path
) -> None:
    store = BlobStore(tmp_path / "blobs")
    gb.init(
        agent="triage",
        version="test",
        env="dev",
        collector=configured_collector,
        blob_store=store,
        redaction_hooks=(
            lambda value: value.replace("secret", "[redacted]")
            if isinstance(value, str)
            else value,
        ),
    )

    @gb.trace
    def traced() -> None:
        with gb.span(
            "llm.complete",
            kind="llm",
            prompt="prompt=secret",
            completion="completion=secret",
        ):
            pass

    traced()
    assert gb.flush(timeout=1)

    span_event = next(
        event for event in configured_collector.events if isinstance(event, SpanEvent)
    )
    assert span_event.prompt_ref is not None
    assert span_event.completion_ref is not None
    assert store.get(span_event.prompt_ref) == b"prompt=[redacted]"
    assert store.get(span_event.completion_ref) == b"completion=[redacted]"


def test_capture_input_redacts_and_sets_the_completed_trace_reference(
    configured_collector: RecordingCollector, tmp_path: Path
) -> None:
    store = BlobStore(tmp_path / "blobs")
    gb.init(
        agent="triage",
        version="test",
        env="dev",
        collector=configured_collector,
        blob_store=store,
        redaction_hooks=(
            lambda value: value.replace("secret", "[redacted]")
            if isinstance(value, str)
            else value,
        ),
    )

    @gb.trace
    def traced() -> None:
        gb.capture_input("input=secret")

    traced()
    assert gb.flush(timeout=1)

    completed_trace = [
        event
        for event in configured_collector.events
        if isinstance(event, TraceEvent) and event.ended_at is not None
    ][0]
    assert completed_trace.input_ref is not None
    assert store.get(completed_trace.input_ref) == b"input=[redacted]"


def test_blob_capture_does_not_block_the_traced_agent(
    configured_collector: RecordingCollector,
) -> None:
    class SlowBlobStore:
        def __init__(self) -> None:
            self.started = Event()
            self.release = Event()

        def put(self, content: bytes) -> str:
            del content
            self.started.set()
            self.release.wait(timeout=1)
            return "a" * 64

    store = SlowBlobStore()
    gb.init(
        agent="triage", version="test", env="dev", collector=configured_collector, blob_store=store
    )

    @gb.trace
    def traced() -> None:
        with gb.span("llm.complete", kind="llm", prompt="prompt"):
            pass

    started_at = perf_counter()
    traced()

    assert perf_counter() - started_at < 0.1
    assert store.started.wait(timeout=1)
    store.release.set()
    assert gb.flush(timeout=1)


def test_trace_state_identity_fields_are_immutable() -> None:
    state = TraceState(
        trace_id="trace",
        agent="triage",
        version="test",
        environment="dev",
        started_at=datetime.now(UTC),
    )

    with pytest.raises(FrozenInstanceError):
        state.agent = "other"  # type: ignore[misc]


def test_deeply_nested_spans_each_emit_exactly_once(
    configured_collector: RecordingCollector,
) -> None:
    """Each span exit merges its own event with its already-completed
    descendants into its parent; a chain N levels deep must still emit exactly
    N span events, correctly parented, however that merging is implemented."""

    @gb.trace
    def traced() -> None:
        with gb.span("level-0", kind="compute"):
            with gb.span("level-1", kind="compute"):
                with gb.span("level-2", kind="compute"):
                    with gb.span("level-3", kind="compute"):
                        pass

    traced()

    spans = [event for event in configured_collector.events if isinstance(event, SpanEvent)]
    assert sorted(span.name for span in spans) == ["level-0", "level-1", "level-2", "level-3"]
    by_name = {span.name: span for span in spans}
    assert by_name["level-0"].parent_span_id is None
    assert by_name["level-1"].parent_span_id == by_name["level-0"].span_id
    assert by_name["level-2"].parent_span_id == by_name["level-1"].span_id
    assert by_name["level-3"].parent_span_id == by_name["level-2"].span_id


def test_nested_async_traces_propagate_context_without_changing_return_value(
    configured_collector: RecordingCollector,
) -> None:
    @gb.trace
    async def child() -> str:
        await asyncio.sleep(0)
        with gb.span("child", kind="compute"):
            return "async-result"

    @gb.trace
    async def parent() -> str:
        return await child()

    assert asyncio.run(parent()) == "async-result"
    traces = [event for event in configured_collector.events if isinstance(event, TraceEvent)]
    spans = [event for event in configured_collector.events if isinstance(event, SpanEvent)]
    assert len(traces) == 2
    assert traces[0].trace_id == spans[0].trace_id == traces[1].trace_id


def test_parallel_async_tasks_keep_trace_contexts_isolated(
    configured_collector: RecordingCollector,
) -> None:
    @gb.trace
    async def traced(name: str) -> str:
        await asyncio.sleep(0)
        with gb.span(name, kind="compute"):
            await asyncio.sleep(0)
        return name

    async def run_parallel() -> list[str]:
        return await asyncio.gather(traced("first"), traced("second"))

    assert asyncio.run(run_parallel()) == ["first", "second"]

    spans = [event for event in configured_collector.events if isinstance(event, SpanEvent)]
    assert {span.name for span in spans} == {"first", "second"}
    assert len({span.trace_id for span in spans}) == 2


def test_decision_owns_all_evidence_until_it_is_completed(
    configured_collector: RecordingCollector,
) -> None:
    @gb.trace
    def decide() -> None:
        with gb.decision_context(
            entity_type="sku_dc", entity_id="sku-1", decision_type="flag_exception"
        ) as decision:
            gb.evidence(
                evidence_id="inventory",
                source_system="fulfillment",
                source_ref="item/sku-1",
                fields={"on_hand": 0, "lead_time_days": 14},
                weight=0.8,
            )
            decision.complete(
                recommendation={"action": "review"},
                rationale="Inventory is low.",
                rationale_citations=["inventory"],
                confidence=0.8,
                alternatives_considered=[{"action": "ignore"}],
            )

    decide()

    decision = next(
        event for event in configured_collector.events if isinstance(event, DecisionEvent)
    )
    evidence = [event for event in configured_collector.events if isinstance(event, EvidenceEvent)]
    assert len(evidence) == 2
    assert {event.field_name for event in evidence} == {"on_hand", "lead_time_days"}
    assert all(event.decision_id == decision.decision_id for event in evidence)
    assert all(event.weight == 0.8 for event in evidence)
    assert configured_collector.events.index(decision) < configured_collector.events.index(
        evidence[0]
    )


def test_decision_id_is_available_to_submit_and_matches_event(
    configured_collector: RecordingCollector,
) -> None:
    @gb.trace
    def decide() -> str | None:
        with gb.decision_context(entity_type="sku", entity_id="1", decision_type="flag") as scope:
            identifier = scope.decision_id
            scope.complete(recommendation={}, rationale="", rationale_citations=[],
                           confidence=0.5, alternatives_considered=[])
            return identifier

    identifier = decide()
    assert identifier is not None
    event = next(e for e in configured_collector.events if isinstance(e, DecisionEvent))
    assert identifier == event.decision_id


def test_decision_id_is_none_when_tracing_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GLASSBOX_ENABLED", "0")
    gb.init(agent="triage", version="test")
    with gb.decision_context(entity_type="sku", entity_id="1", decision_type="flag") as scope:
        assert scope.decision_id is None


def test_nested_decision_contexts_are_rejected(configured_collector: RecordingCollector) -> None:
    @gb.trace
    def decide() -> None:
        with gb.decision_context(entity_type="sku", entity_id="1", decision_type="flag"):
            with gb.decision_context(entity_type="sku", entity_id="2", decision_type="flag"):
                pass

    with pytest.raises(RuntimeError, match="nested decision"):
        decide()
    assert not [event for event in configured_collector.events if isinstance(event, DecisionEvent)]


def test_incomplete_decision_discards_evidence_and_rate_limits_warning(
    configured_collector: RecordingCollector, caplog: pytest.LogCaptureFixture
) -> None:
    @gb.trace
    def decide() -> None:
        for entity_id in ("1", "2"):
            with gb.decision_context(entity_type="sku", entity_id=entity_id, decision_type="flag"):
                gb.evidence(
                    evidence_id="inventory",
                    source_system="fulfillment",
                    source_ref="item",
                    fields={"on_hand": 0},
                )

    with caplog.at_level(logging.WARNING, logger="glassbox.sdk"):
        decide()

    assert not [event for event in configured_collector.events if isinstance(event, DecisionEvent)]
    assert not [event for event in configured_collector.events if isinstance(event, EvidenceEvent)]
    assert sum("incomplete decision" in record.message for record in caplog.records) == 1


def test_redaction_runs_before_evidence_is_emitted(
    configured_collector: RecordingCollector,
) -> None:
    gb.init(
        agent="triage",
        version="test",
        env="dev",
        collector=configured_collector,
        redaction_hooks=(
            lambda value: (
                value.replace("secret", "[redacted]") if isinstance(value, str) else value
            ),
        ),
    )

    @gb.trace
    def decide() -> None:
        with gb.decision_context(
            entity_type="sku", entity_id="1", decision_type="flag"
        ) as decision:
            gb.evidence(
                evidence_id="inventory",
                source_system="fulfillment",
                source_ref="item/secret",
                fields={"note": "secret"},
            )
            decision.complete(
                recommendation={"note": "secret"},
                rationale="secret",
                rationale_citations=["inventory"],
                confidence=0.5,
                alternatives_considered=[],
            )

    decide()

    decision = next(
        event for event in configured_collector.events if isinstance(event, DecisionEvent)
    )
    evidence = next(
        event for event in configured_collector.events if isinstance(event, EvidenceEvent)
    )
    assert decision.recommendation == {"note": "[redacted]"}
    assert decision.rationale == "[redacted]"
    assert evidence.source_ref == "item/[redacted]"
    assert evidence.field_value == "[redacted]"


def test_sdk_persists_a_completed_trace_tree_through_the_collector(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "glassbox.sqlite3")
    repository = Repository(database)
    collector = Collector(repository)
    gb.init(agent="triage", version="test", env="dev", collector=collector)

    @gb.trace
    def decide() -> None:
        with gb.span("retrieve", kind="retrieval"):
            with gb.decision_context(
                entity_type="sku", entity_id="1", decision_type="flag"
            ) as decision:
                gb.evidence(
                    evidence_id="inventory",
                    source_system="fulfillment",
                    source_ref="item/1",
                    fields={"on_hand": 0},
                )
                decision.complete(
                    recommendation={"action": "review"},
                    rationale="inventory is low",
                    rationale_citations=["inventory"],
                    confidence=0.8,
                    alternatives_considered=[],
                )

    decide()
    assert gb.flush(timeout=1) is True
    assert collector.shutdown(timeout=1) is True

    trace_id = database.connection.execute("SELECT trace_id FROM traces").fetchone()[0]
    tree = repository.trace_tree(trace_id)
    assert tree is not None
    assert tree.trace.ended_at is not None
    assert len(tree.spans) == 1
    assert len(tree.decisions) == 1
    assert tree.decisions[0].evidence[0].evidence_id == "inventory"


def test_nested_spans_persist_in_parent_before_child_order_through_the_collector(
    tmp_path: Path,
) -> None:
    database = Database.open(tmp_path / "glassbox.sqlite3")
    repository = Repository(database)
    collector = Collector(repository)
    gb.init(agent="triage", version="test", env="dev", collector=collector)

    @gb.trace
    def traced() -> None:
        with gb.span("parent", kind="compute"):
            with gb.span("child", kind="compute"):
                pass

    traced()
    assert gb.flush(timeout=1) is True
    assert collector.shutdown(timeout=1) is True

    trace_id = database.connection.execute("SELECT trace_id FROM traces").fetchone()[0]
    tree = repository.trace_tree(trace_id)
    assert tree is not None
    assert tree.trace.status == "ok"
    assert collector.dropped_events == collector.failed_events == 0
    assert [span.name for span in tree.spans] == ["parent", "child"]
    assert tree.spans[1].parent_span_id == tree.spans[0].span_id
