# Query error migration (LightRAG 1.5.8)

OntoRAG now raises retrieval and answering-model errors from `aquery`,
`aquery_llm`, and their synchronous counterparts. Previously `aquery_llm`
converted those exceptions into a failure dictionary with `content=None`,
which made a failed query look like an empty answer. `aquery_data` continues
to propagate operational errors.

Callers should catch the provider or storage exceptions they can recover
from around the query call. With streaming, also handle errors around
`async for`: a provider can fail after returning its iterator. The original
exception is preserved; there is no new generic query-error wrapper.

An empty retrieval is still a valid outcome. Structured methods return
`status="failure"` and `metadata.failure_reason="no_results"`; answer methods
return the existing canned no-context text with `llm_generated=false`.
A result without retrieval data, such as empty extracted keywords, now uses
that same envelope instead of an empty dictionary.

| REST request | Failure response |
| --- | --- |
| `/query` or `/query/data` | HTTP 500 with a generic message and error ID |
| `/query/stream`, before streaming starts | HTTP 500 with the same safe detail |
| `/query/stream`, after progress or answer streaming starts | An NDJSON `error` object; the HTTP status is already 200 |
| Ollama-compatible `/api/chat`, before streaming starts | HTTP 500 |

Streaming clients must inspect every NDJSON record for `error` and must not
show a partial answer as a completed answer after receiving it. Error records
in the query stream contain a generic message and error ID, not provider
exception text. Server logs retain diagnostic details.

A non-streaming response containing only a `<think>` trace is rejected before
it enters the answer cache. It raises `ReasoningOnlyResponseError`, or
`EmptyTruncatedResponseError` when marked as token-limit truncated. Existing
reasoning-only cache entries are treated as misses and regenerated. Responses
containing both reasoning and answer text remain valid; truncated answers
with usable text retain their existing best-effort behavior and are not cached.
This guard does not buffer or inspect streaming traces.

`query(..., stream=True)` can return an **async** iterator, not a synchronous
iterator. It can also return a string for a cache hit, no results, or a provider
that does not stream. Prefer `await aquery(...)` for streaming and pass
`stream=False` when a synchronous caller needs text.

OntoRAG's retrieval preparation, evidence verification and retry, visual
retrieval options, and role-specific model wrappers remain in place.

## Keyword provider compatibility

`KEYWORD_EXTRACTION_JSON_MODE` (or the core constructor's
`keyword_extraction_json_mode`) accepts `auto`, `json_object`, or `none`.
The default `auto` requests provider-enforced JSON first. When a provider
explicitly rejects `response_format=json_object`, extraction retries the same
prompt once without the constraint. Authentication, quota, server, transport,
and unrelated request failures still propagate. A failed fallback also propagates.
Use `json_object` to require the constraint or `none` for a known incompatible
provider. Invalid values fail at construction; valid values are case-insensitive.

The parser recovers repeated or corrected JSON objects and numbered prose
prefixes, but never promotes an array element into the entire answer. Successful
normalized keywords retain the existing cache behavior; truncated output is
still not cached. These fixes are ported from the reviewed post-release upstream
main snapshot, rather than claimed as part of the v1.5.8 release itself.
