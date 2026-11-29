"""Opt-in, bounded operation evidence; never a recovery or retry authority.

Only identifiers, fixed classifications and timings enter this recorder. No
exception text, document bodies, paths, model names or provider responses do.
Export snapshots from application code, outside ingestion and its locks.
"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from typing import Literal

from ontorag.exceptions import (
    IndexFlushError,
    PipelineCancelledException,
    PipelineRecoveryRequiredError,
    RecoveryAnchorMissingError,
)
from ontorag.parser.exceptions import ParsePipelineCancelled

Stage = Literal["enqueue", "parse", "analyze", "process", "extract", "merge", "purge"]
_STAGES = frozenset(Stage.__args__)


@dataclass(frozen=True, slots=True)
class OperationEvent:
    trace_id: str
    operation_id: str
    attempt_id: str
    dependency_id: str | None
    doc_id: str
    stage: Stage
    event: Literal["started", "succeeded", "failed", "cancelled"]
    timestamp: float
    duration_ms: float | None
    failure_category: str | None


class OperationTraceRecorder:
    """A bounded, process-local ring with no I/O, callbacks, tasks or waits.

    Oldest events are evicted, including unfinished pairs. Snapshots are
    diagnostic samples, never durable evidence of completion. Attach a recorder
    to ``rag.operation_trace`` to opt in. It is intentionally shared when the
    runtime configuration is deep-copied.
    """

    def __init__(self, capacity: int = 1024):
        if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity < 1:
            raise ValueError("trace capacity must be a positive integer")
        self._events: deque[OperationEvent] = deque(maxlen=capacity)
        self.dropped_events = 0

    def __deepcopy__(self, memo):
        return self

    def _append(self, event: OperationEvent) -> None:
        if len(self._events) == self._events.maxlen:
            self.dropped_events += 1
        self._events.append(event)

    def record(self, event: OperationEvent) -> None:
        # Observability failure must not turn a completed storage write into a
        # retry, nor prevent a cancellation or FAILED status from being saved.
        try:
            self._append(event)
        except Exception:
            pass

    def snapshot(self) -> tuple[OperationEvent, ...]:
        return tuple(self._events)


def _failure_category(error: BaseException) -> str:
    if isinstance(
        error,
        (asyncio.CancelledError, PipelineCancelledException, ParsePipelineCancelled),
    ):
        return "cancelled"
    if isinstance(error, RecoveryAnchorMissingError):
        return "recovery_anchor_missing"
    if isinstance(error, PipelineRecoveryRequiredError):
        return "recovery_required"
    if isinstance(error, IndexFlushError):
        return "storage_flush"
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, ConnectionError):
        return "dependency_unavailable"
    if isinstance(error, (ValueError, TypeError)):
        return "invalid_input"
    return "operation_failed"


_current: ContextVar[OperationSpan | None] = ContextVar(
    "ontorag_operation", default=None
)


class OperationSpan:
    """Context manager with explicit failure marking for swallowed exceptions."""

    def __init__(self, recorder, doc_id, stage, parent=None):
        self.recorder = recorder
        self.doc_id = doc_id
        self.stage = stage
        self.parent = parent
        self.operation_id = uuid.uuid4().hex if recorder is not None else ""
        self.trace_id = parent.trace_id if parent else self.operation_id
        self.attempt_id = parent.attempt_id if parent else self.operation_id
        self.dependency_id = parent.operation_id if parent else None
        self.outcome = "succeeded"
        self.failure_category = None
        self._active = False
        self._started = 0.0

    def _emit(self, event, duration_ms=None):
        if self.recorder is None:
            return
        try:
            self.recorder.record(
                OperationEvent(
                    trace_id=self.trace_id,
                    operation_id=self.operation_id,
                    attempt_id=self.attempt_id,
                    dependency_id=self.dependency_id,
                    doc_id=self.doc_id,
                    stage=self.stage,
                    event=event,
                    timestamp=time.time(),
                    duration_ms=duration_ms,
                    failure_category=self.failure_category,
                )
            )
        except Exception:
            pass

    def __enter__(self):
        self._started = time.monotonic()
        self._active = True
        self._token = _current.set(self)
        self._emit("started")
        return self

    def fail(self, error: BaseException):
        self.failure_category = _failure_category(error)
        self.outcome = "cancelled" if self.failure_category == "cancelled" else "failed"

    def cancel(self):
        self.failure_category = "cancelled"
        self.outcome = "cancelled"

    def __exit__(self, exc_type, exc, tb):
        if exc is not None:
            self.fail(exc)
        self._emit(self.outcome, max(0.0, (time.monotonic() - self._started) * 1000))
        self._active = False
        _current.reset(self._token)
        # A child failure that the state machine handles still makes its active
        # enclosing operation fail; completed predecessor stages stay successful.
        if (
            self.parent is not None
            and self.parent._active
            and self.outcome != "succeeded"
        ):
            self.parent.outcome = self.outcome
            self.parent.failure_category = self.failure_category
        return False


def trace_operation(owner, doc_id: str, stage: Stage, *, parent=None) -> OperationSpan:
    """Start a stage, inheriting the active operation only for this document.

    ``parent`` may be a completed predecessor from another worker's queue.
    Attempts are opaque IDs, fresh per pipeline pass; no retry counters or
    recovery metadata are read or changed to produce them.
    """
    if stage not in _STAGES:
        raise ValueError("unknown operation trace stage")
    recorder = getattr(owner, "operation_trace", None)
    if not isinstance(recorder, OperationTraceRecorder):
        recorder = None
    identifier = doc_id[:256] if isinstance(doc_id, str) else ""
    if parent is None:
        parent = _current.get()
    if parent is not None and (
        parent.doc_id != identifier or parent.recorder is not recorder
    ):
        parent = None
    # Bound caller-controlled identifiers too. No str() on arbitrary objects.
    return OperationSpan(recorder, identifier, stage, parent)


def fail_current_operation(error: BaseException) -> None:
    span = _current.get()
    if span is not None:
        span.fail(error)


def cancel_current_operation() -> None:
    span = _current.get()
    if span is not None:
        span.cancel()


def trace_operation_method(*, stage: Stage, doc_argument: str = "doc_id"):
    """Trace an async method without altering its result or exception handling."""
    if stage not in _STAGES:
        raise ValueError("unknown operation trace stage")

    def decorate(method):
        signature = inspect.signature(method)

        @wraps(method)
        async def traced(self, *args, **kwargs):
            bound = signature.bind(self, *args, **kwargs)
            doc_id = bound.arguments.get(doc_argument, "")
            with trace_operation(self, doc_id, stage):
                return await method(self, *args, **kwargs)

        return traced

    return decorate
