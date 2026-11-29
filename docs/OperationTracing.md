# Operation tracing

OntoRAG can retain bounded, structured evidence of document processing and recovery operations. Tracing is optional and disabled by default. It does not change retries, deduplication, storage ordering, recovery anchors, purge journals, or the pipeline's admission rules.

```python
from dataclasses import asdict

from ontorag.operation_trace import OperationTraceRecorder

rag.operation_trace = OperationTraceRecorder(capacity=1024)
# Run ingestion using the normal API.
# Export outside ingestion, after releasing application/storage locks:
events = [asdict(event) for event in rag.operation_trace.snapshot()]
```

The recorder is an in-memory ring. It performs no network or disk I/O and invokes no callbacks. Once full, it evicts the oldest event and increments `dropped_events`. A slow exporter cannot block ingestion because ingestion never calls it. Snapshot consumers choose their own destination and retention policy. Recorder failures are suppressed without logging their exception text. The recorder remains shared when runtime configuration is deep-copied.

## Event contract

Every event contains only these fields:

| Field | Meaning |
| --- | --- |
| `trace_id` | Opaque ID shared by one document-processing attempt and its nested operations. |
| `operation_id` | Opaque ID for one stage invocation. |
| `attempt_id` | Opaque attempt identity, fresh on a new pipeline pass; it is not a durable retry counter. |
| `dependency_id` | The predecessor or enclosing operation ID, or `null`. |
| `doc_id` | Document identifier, limited to 256 characters. Use opaque identifiers if caller-supplied IDs could contain sensitive text. |
| `stage` | A fixed stage name. |
| `event` | `started`, `succeeded`, `failed`, or `cancelled`. |
| `timestamp` | Wall-clock Unix seconds when the event was emitted. |
| `duration_ms` | Elapsed monotonic time for terminal events; `null` for starts. |
| `failure_category` | A fixed classification, or `null` on success. |

No body, prompt, response, path, endpoint, model/provider setting, exception message, traceback, arbitrary exception class name, or credential is included. Failure categories are `cancelled`, `recovery_anchor_missing`, `recovery_required`, `storage_flush`, `timeout`, `dependency_unavailable`, `invalid_input`, and `operation_failed`. These are broad diagnostic categories; they do not claim to identify the underlying cause of every provider or backend error.

## Pipeline coverage

Actual parse, analysis, and processing workers emit start and terminal events. Queue hand-offs carry trace linkage in the batch context, separate from the queue's document payload and persistent metadata. Parsing short-circuits that do not feed analysis release that linkage. Failures caught and persisted as FAILED still emit failed events; cooperative cancellation and task cancellation emit cancelled events.

Processing contains separate `extract` and `merge` operations. `extract` includes chunk preparation, embedding/chunk writes, and entity extraction. `merge` includes graph merging, the derived-store flush, and the final PROCESSED transition. Thus a flush failure cannot produce a successful merge trace. Child failures also mark the active enclosing processing operation failed.

Purge operations use the same task context when called during resume, so their IDs link to the active processing operation. A standalone purge starts its own trace. The tracing decorator preserves the purge method's return value and raised exception; it grants no permission to delete and supplies no proof of attribution.

## Limits and recovery

Trace evidence is process-local and best effort. Capacity eviction, recorder failure, process exit, or a crash can leave an unmatched start or terminal event. Exporting does not make a trace authoritative: a failed operation may already have performed durable writes, and a successful operation may be followed by a later failure. Stage success includes existing legitimate skips, such as configured analysis or KG skips; it does not certify that an LLM or graph mutation ran.

Always use `doc_status`, write-ahead anchors, and purge journals to decide what can be retried, resumed, or deleted. Never infer `kg_write_state`, repair anchors, replay writes, or enqueue a FAILED document from trace events. An ordinary follow-up run still leaves FAILED documents alone; a manual retry follows the existing sticky-request protocol and creates a new trace attempt.

Offline regression coverage lives in `tests/pipeline/test_operation_trace.py`: bounded retention and safe fields, stage dependency linkage, failure injection across all major stages, sink failure isolation, cooperative/external cancellation, duplicate enqueue, and explicit retry without duplicate chunks.
