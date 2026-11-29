"""Operation evidence stays bounded and cannot become scheduling authority."""

import asyncio
from copy import deepcopy
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ontorag.base import DocStatus
from ontorag.operation_trace import (
    OperationTraceRecorder,
    trace_operation,
    trace_operation_method,
)
from ontorag.parser.exceptions import ParsePipelineCancelled
from ontorag.utils import compute_mdhash_id
from tests.pipeline.conftest import request_failed_retry
from tests.pipeline.test_processed_after_flush import _build_rag

pytestmark = pytest.mark.offline


def test_ring_is_bounded_and_events_have_only_safe_fields():
    recorder = OperationTraceRecorder(capacity=3)
    owner = SimpleNamespace(operation_trace=recorder)
    for _ in range(4):
        with trace_operation(owner, "doc-id", "parse") as span:
            span.fail(RuntimeError("synthetic-private-body-and-credential"))
    events = recorder.snapshot()
    assert len(events) == 3
    assert recorder.dropped_events == 5
    assert deepcopy(recorder) is recorder
    assert set(asdict(events[-1])) == {
        "trace_id",
        "operation_id",
        "attempt_id",
        "dependency_id",
        "doc_id",
        "stage",
        "event",
        "timestamp",
        "duration_ms",
        "failure_category",
    }
    assert "synthetic-private" not in repr(events)
    assert events[-1].failure_category == "operation_failed"
    assert events[-1].duration_ms >= 0


@pytest.mark.parametrize("capacity", [0, -1, True, 1.5])
def test_invalid_capacity(capacity):
    with pytest.raises(ValueError):
        OperationTraceRecorder(capacity)


@pytest.mark.asyncio
async def test_nested_decorator_preserves_failure_and_cancellation():
    class Owner:
        operation_trace = OperationTraceRecorder()

        @trace_operation_method(stage="purge")
        async def purge(self, doc_id, error=None):
            if error:
                raise error
            return 42

    owner = Owner()
    with trace_operation(owner, "doc-id", "extract") as outer:
        assert await owner.purge("doc-id") == 42
    events = owner.operation_trace.snapshot()
    assert events[1].dependency_id == outer.operation_id
    assert len({e.trace_id for e in events}) == 1
    for error in [TimeoutError("sensitive-message"), asyncio.CancelledError()]:
        with pytest.raises(type(error)):
            await owner.purge(doc_id="doc-id", error=error)
    assert owner.operation_trace.snapshot()[-1].event == "cancelled"
    assert owner.operation_trace.snapshot()[-3].failure_category == "timeout"
    assert "sensitive-message" not in repr(owner.operation_trace.snapshot())


async def _enqueue(rag):
    await rag.apipeline_enqueue_documents(
        "synthetic content body", file_paths="trace.txt"
    )
    return compute_mdhash_id("trace.txt", prefix="doc-")


@pytest.mark.asyncio
async def test_pipeline_links_workers_and_duplicate_enqueue_adds_no_contributions(
    tmp_path,
):
    rag = await _build_rag(tmp_path)
    rag.operation_trace = OperationTraceRecorder()
    try:
        doc_id = await _enqueue(rag)
        await rag.apipeline_process_enqueue_documents()
        status = await rag.doc_status.get_by_id(doc_id)
        assert status["status"] == DocStatus.PROCESSED
        chunks = status["chunks_list"]
        events = rag.operation_trace.snapshot()
        assert {e.stage for e in events} >= {
            "parse",
            "analyze",
            "process",
            "extract",
            "merge",
        }
        assert all(e.doc_id == doc_id for e in events)
        assert len({e.trace_id for e in events}) == 1
        started = {e.stage: e for e in events if e.event == "started"}
        assert started["analyze"].dependency_id == started["parse"].operation_id
        assert started["process"].dependency_id == started["analyze"].operation_id
        assert "synthetic content body" not in repr(events)
        assert "trace.txt" not in repr(events)
        await _enqueue(rag)
        await rag.apipeline_process_enqueue_documents()
        assert rag.operation_trace.snapshot() == events
        assert (await rag.doc_status.get_by_id(doc_id))["chunks_list"] == chunks
    finally:
        await rag.finalize_storages()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["parse", "analyze", "extract", "merge", "flush"])
async def test_pipeline_injected_failure_retains_status_and_safe_evidence(
    tmp_path, monkeypatch, stage
):
    rag = await _build_rag(tmp_path)
    rag.operation_trace = OperationTraceRecorder()
    try:
        doc_id = await _enqueue(rag)
        failing = AsyncMock(
            side_effect=RuntimeError("synthetic-private-failure-message")
        )
        with monkeypatch.context() as patch:
            if stage == "parse":
                patch.setattr(
                    "ontorag.pipeline.get_parser",
                    lambda *a, **kw: SimpleNamespace(parse=failing),
                )
            elif stage == "analyze":
                patch.setattr(rag, "analyze_multimodal", failing)
            elif stage == "extract":
                patch.setattr(rag, "_process_extract_entities", failing)
            elif stage == "merge":
                patch.setattr("ontorag.pipeline.merge_nodes_and_edges", failing)
            else:
                patch.setattr(rag.entities_vdb, "index_done_callback", failing)
            await rag.apipeline_process_enqueue_documents()
        status = await rag.doc_status.get_by_id(doc_id)
        assert status["status"] == DocStatus.FAILED
        events = rag.operation_trace.snapshot()
        expected_stage = "merge" if stage == "flush" else stage
        assert any(e.stage == expected_stage and e.event == "failed" for e in events)
        assert "synthetic-private-failure-message" not in repr(events)
        # An automatic follow-up must NOT retry FAILED rows just because a trace exists.
        before = len(events)
        await rag.apipeline_process_enqueue_documents()
        assert len(rag.operation_trace.snapshot()) == before
    finally:
        await rag.finalize_storages()


@pytest.mark.asyncio
async def test_broken_sink_does_not_change_success_or_retry(tmp_path, monkeypatch):
    rag = await _build_rag(tmp_path)
    rag.operation_trace = OperationTraceRecorder()

    def broken_append(event):
        raise RuntimeError("sink down")

    monkeypatch.setattr(rag.operation_trace, "_append", broken_append)
    try:
        doc_id = await _enqueue(rag)
        await rag.apipeline_process_enqueue_documents()
        assert (await rag.doc_status.get_by_id(doc_id))["status"] == DocStatus.PROCESSED
        assert rag.operation_trace.snapshot() == ()
    finally:
        await rag.finalize_storages()


@pytest.mark.asyncio
async def test_cooperative_cancel_is_distinct_from_parse_failure(tmp_path, monkeypatch):
    rag = await _build_rag(tmp_path)
    rag.operation_trace = OperationTraceRecorder()
    try:
        doc_id = await _enqueue(rag)
        parser = SimpleNamespace(
            parse=AsyncMock(side_effect=ParsePipelineCancelled("cancelled"))
        )
        with monkeypatch.context() as patch:
            patch.setattr("ontorag.pipeline.get_parser", lambda *a, **kw: parser)
            await rag.apipeline_process_enqueue_documents()
        assert (await rag.doc_status.get_by_id(doc_id))["status"] == DocStatus.FAILED
        assert rag.operation_trace.snapshot()[-1].event == "cancelled"
        assert rag.operation_trace.snapshot()[-1].failure_category == "cancelled"
    finally:
        await rag.finalize_storages()


@pytest.mark.asyncio
async def test_external_cancellation_closes_active_trace_and_releases_busy(
    tmp_path, monkeypatch
):
    rag = await _build_rag(tmp_path)
    rag.operation_trace = OperationTraceRecorder()
    entered = asyncio.Event()

    async def blocked_parse(*args):
        entered.set()
        await asyncio.Event().wait()

    try:
        await _enqueue(rag)
        parser = SimpleNamespace(parse=blocked_parse)
        with monkeypatch.context() as patch:
            patch.setattr("ontorag.pipeline.get_parser", lambda *a, **kw: parser)
            task = asyncio.create_task(rag.apipeline_process_enqueue_documents())
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
        assert rag.operation_trace.snapshot()[-1].event == "cancelled"
        from ontorag.kg.shared_storage import get_namespace_data

        status = await get_namespace_data("pipeline_status", workspace=rag.workspace)
        assert not status["busy"]
    finally:
        await rag.finalize_storages()


@pytest.mark.asyncio
async def test_explicit_retry_gets_new_attempt_without_duplicate_chunks(
    tmp_path, monkeypatch
):
    rag = await _build_rag(tmp_path)
    rag.operation_trace = OperationTraceRecorder()
    try:
        doc_id = await _enqueue(rag)
        with monkeypatch.context() as patch:
            patch.setattr(
                "ontorag.pipeline.merge_nodes_and_edges",
                AsyncMock(side_effect=RuntimeError("injected")),
            )
            await rag.apipeline_process_enqueue_documents()
        assert (await rag.doc_status.get_by_id(doc_id))["status"] == DocStatus.FAILED
        first_attempt = rag.operation_trace.snapshot()[0].attempt_id
        await request_failed_retry(rag)
        await rag.apipeline_process_enqueue_documents()
        status = await rag.doc_status.get_by_id(doc_id)
        assert status["status"] == DocStatus.PROCESSED
        assert len(status["chunks_list"]) == len(set(status["chunks_list"])) == 1
        starts = [
            e
            for e in rag.operation_trace.snapshot()
            if e.stage == "parse" and e.event == "started"
        ]
        assert len(starts) == 2
        assert starts[1].attempt_id != first_attempt
    finally:
        await rag.finalize_storages()
