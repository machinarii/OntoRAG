# Graph engineering in OntoRAG

These capabilities implement the five opportunities identified in
[the graph-engineering review](UpstreamLightRAGReview.md). They are opt-in. Offline
regressions establish behavior, not a measured retrieval-quality gain on a real
corpus. Keep candidate budgets and model settings fixed when comparing profiles.

## Evidence evaluation

Use the [evidence evaluation guide](GraphEvidenceEvaluation.md) and labelled
fixture corpus to compare retrieval modes and one-variable ablations. Human
labels define support; matching a cited source is not proof that a claim is true.
Missing metering or human labels produce unknown metrics, not invented scores.

## Ontology validation

For missing types, connections or hierarchies, the [agent-managed ontology registry](CustomOntology.md) provides reviewed custom definitions and pinned snapshot adapters. It keeps model proposals separate from active extraction rules.

Pass an `OntologyPolicy` as `OntoRAG(kg_extraction_validator=policy, ...)`:

```python
from ontorag.ontology import OntologyPolicy

policy = OntologyPolicy(
    entity_types={"person", "organization"},
    relation_rules={("person", "works for", "organization")},
)
```

Entity types and comma-separated relation keywords match case-insensitively.
Entity types also remove spaces to match extraction normalization.
Omit `relation_rules` to constrain only types and endpoints. Empty rule sets
reject all relations. These entity types are independent of document YAGO classes.

A custom sync or async hook receives `(chunk_id, text, nodes, edges)` and must
return a pair of dictionary subsets. It may remove records but cannot modify
names, descriptions, provenance, or inject new records. Invalid hook output or
exceptions fail the chunk. Removing a node also removes its incident relations;
merge cannot recreate it as an UNKNOWN endpoint. Logs record rejection counts by
reason for the built-in policy. Empty accepted extraction remains legitimate and
continues through the existing write-ahead-anchor protocol.

Validation runs after gleaning and before core-generated image/table/equation
records. Cache replay uses the same filter and multimodal injection. A policy
change is not a retroactive graph cleanup: when a rebuild cannot certify every
surviving contribution, it raises `OntologyValidationError` rather than restoring
old rejected semantic fields. Missing/unusable extraction caches also refuse
policy-enabled rebuilds. Existing purge journals remain the recovery authority;
resolve the policy/data incompatibility before retrying. Test a new policy against
labelled data before enabling it on an existing workspace.

## Recovery traces

See [operation tracing](OperationTracing.md). Attach a bounded recorder with
`OntoRAG(operation_trace=recorder, ...)`. Pipeline and purge events carry IDs,
stages, dependency links, timings and fixed failure categories, never document
text or exception messages. Export snapshots outside the ingestion path. Traces
are process-local diagnostic samples, not a durable scheduler or retry counter.

## Bounded graph expansion

SDK and REST query options:

```json
{
  "mode": "mix",
  "graph_expansion_hops": 2,
  "graph_expansion_max_candidates": 40,
  "graph_expansion_max_calls": 12,
  "graph_expansion_timeout": 1.0
}
```

The default hop count is zero. Maximums are 3 hops, 200 candidates, 50 extra
storage calls and 10 seconds. Walks start from retrieved entities, skip
high-degree hubs before requesting adjacency, and require relation-chunk tracking
plus existing source chunks for every edge. They never substitute truncated
graph `source_id` for missing authoritative tracking. Each hop applies the
existing document-version/date filters before following its next edge. Storage
instances enforce the existing workspace boundary.

Paths rank by query-term coverage in their supporting chunks, then shorter path
length and deterministic entity-name ordering. This is a transparent lexical
path ranker, not a learned semantic reranker. Chunks enter the existing merge,
reranking and token-budget stages. Returned `data.evidence_paths` only includes
paths with at least one retained supporting chunk per edge; dropped evidence
cannot be advertised as present. Budget exhaustion discards the entire expansion
and keeps ordinary retrieval. Backend failures propagate, and cancellation is
preserved. `metadata.processing_info.graph_expansion` reports the outcome.

No retrieved entities means no expansion (including naive mode). Version-filtered
queries currently use chunk-only seed retrieval, so they do not acquire new
unfiltered graph seeds. The budgets cap graph API batches, not backend internal
RPCs; default batch implementations may perform individual reads. Degree and
adjacency reads are not an atomic snapshot, so a concurrently growing hub can
return a larger response before the result-size guard rejects it.

## Reviewed taxonomy corrections

See [taxonomy feedback](TaxonomyFeedback.md). Confirmed assignments, inferred
predictions and proposed classes remain separate. Only reviewed confirmations
train a published prior. Revocation affects the next published snapshot;
activating a historical snapshot restores its paired vocabulary and learned
counts. The taxonomy stack remains an explicit classifier API, not an automatic
entity-type or document-ingestion rewrite.

## Verification

Verified on 2026-11-28 with Python 3.13 and `PYTHON_DOTENV_DISABLED=1`:
the full non-integration backend suite passed **8,401 tests**, with **47 skipped**
and **154 integration tests deselected**. Ruff 0.15.17 lint/format checks and
`git diff --check` passed. No dependencies were added and no live stores were
migrated. No frontend code changed in this extension pass.

The build/test/review cycle caught and fixed entity-type normalization mismatch,
backend timeout misclassification, unbounded duplicate path provenance, and stale
path scores after context truncation. Tests also cover policy-enabled cache replay,
multimodal preservation, failure/cancellation traces, durable reviewed corrections,
snapshot rollback, and missing or mismatched human evaluation labels.

Remote databases and model services were mocked. The synthetic evaluation corpus
is ready for an explicitly configured deployment run; no corpus-quality improvement,
live migration success, or model cost reduction is claimed by these test results.
