# LightRAG refresh and graph-engineering opportunities

Reviewed 2026-11-28. OntoRAG now adopts the beneficial breaking changes for
configuration identity, embedding baselines, authentication, query errors, and
Python/chunk-size support, alongside the compatible fixes below. See the
[upgrade guide](UpgradeLightRAG158.md) before deploying. This is a manual fork
port, not a claim that every upstream commit or storage format is identical.
OntoRAG's recovery and multimodal features remain in place.

## December 3 refresh

Latest published release remains v1.5.8. Fetched main at
[`c83990451d71fd09fe946fbb0241ed28cfa653b2`](https://github.com/HKUDS/LightRAG/tree/c83990451d71fd09fe946fbb0241ed28cfa653b2)
on 2026-12-03 and compared it with the November 28 snapshot below. The delta
spans 267 files. This remains a selected, tested fork port, not a wholesale merge
or a claim of current-main parity. No dependencies or live stores were upgraded.

| Applied port | Result |
|---|---|
| Gemini embedding batching and dimension defaults (#4852, main batching fix) | Each text is a separate Content; both raw binding and default wrapper request the declared 1536 dimensions. The wrapper now sends dimensions explicitly. Prevents multi-input aggregation and default vector-size mismatch. |
| NVIDIA embedding retry/order safeguards | Permanent budget/quota 429s fail immediately; transient failures retain bounded retries, with SDK nested retries disabled. Indexed vectors return in input order; mixed/duplicate/missing indices or wrong row counts fail rather than associating vectors with the wrong text. Index-less custom responses preserve their supplied order. |
| Chunked rerank extra top_n (#4820 and follow-ups) | Extra-body limits override the document-level limit after aggregation, never the provider's chunk scores. Caller dictionaries remain unchanged. Invalid limits fail before requests. |
| Null reranker response envelopes | Non-object bodies and null DashScope output degrade to no rerank results instead of crashing response parsing. |
| Legacy PPTX tables (#4854) | Recursively read grouped shapes and table cells, escape embedded line breaks/tabs, and exclude hidden merge continuations. Existing ZIP decompression budgets remain. |
| Text bytes-literal prefixes (#4836) | Valid UTF-8 beginning with b' or b" is accepted as literal text. Invalid UTF-8 and empty content still fail. |
| External parser finite time limits | NaN/infinity/invalid download deadlines keep defaults. MinerU invalid/negative polling intervals and nonpositive poll counts keep defaults; zero poll delay remains supported. |

The affected provider, chunker/reranker, external-parser and legacy-parser suites
passed **645 tests**, with **1 skipped**, on Python 3.13 and
`PYTHON_DOTENV_DISABLED=1`. Ruff checks and `git diff --check` passed. Provider
responses are mocked; no live model service or database migration was exercised.

The current-main review also identified larger unported areas: graph admin-write
serialization and replay/recovery changes; vector-container provenance and
embedding usage calibration; broader DOCX/Markdown parsing changes; Unicode
filename reconciliation; provider moderation/error, Responses and caching work;
database initialization/index changes; and frontend accessibility/navigation.
These must be adapted to this fork's recovery and parser contracts independently.
The earlier remaining-work list below still applies. In particular, this patch
does not change existing embedding baselines or re-embed stored data.

The priority feature in this pass is the
[agent-managed custom ontology](CustomOntology.md), based on the
[NVIDIA Auto Ontology code review](AutoOntologyReview.md). It is independent of
these compatibility ports and introduces no NVIDIA runtime dependency.

## Sources and scope

- Latest published release: [LightRAG v1.5.8](https://github.com/HKUDS/LightRAG/releases/tag/v1.5.8),
  published November 23; tag commit `7169588d0a27f86d30e5de48c60301a899e61b93`.
- Post-release main reviewed at
  [`640b3b045a1411647fea3a951a9c7850d84cdcf5`](https://github.com/HKUDS/LightRAG/tree/640b3b045a1411647fea3a951a9c7850d84cdcf5).
- [Awesome-Graph-Engineering](https://github.com/DEEP-JLU/Awesome-Graph-Engineering/tree/7f1f8970a964b55ed9776008897dd05ffd95cd39),
  snapshot `7f1f8970a964b55ed9776008897dd05ffd95cd39`.

The latter is a research collection, not a retrieval engine to vendor. Its
ontology, runtime-state, and evaluation categories inform the proposals below.
Those proposals are engineering judgments based on OntoRAG's implementation;
listing a paper in the collection does not validate its results for this corpus.
No new runtime dependencies, services, or agent frameworks are introduced.

## Applied ports

| Change | Upstream reference | OntoRAG behavior |
|---|---|---|
| Atomic addon updates | [v1.5.8 / #3837](https://github.com/HKUDS/LightRAG/pull/3837) | Materialize `update()` and `\|=` input before mutation. A malformed iterator leaves both configuration and derived-cache state untouched. Successful updates still notify observers. |
| OpenSearch deletion errors | [v1.5.8 storage implementation](https://github.com/HKUDS/LightRAG/blob/7169588d0a27f86d30e5de48c60301a899e61b93/lightrag/kg/opensearch_impl.py) | Check every bulk node, edge, and document-status deletion result. An already-absent record is idempotent success; rejected records and transport errors propagate. Partial graph writes mark search views dirty even when an exception occurs. |
| OpenSearch cosine threshold | [#3957](https://github.com/HKUDS/LightRAG/pull/3957) | Convert Lucene's `(1 + cosine) / 2` score to raw cosine before filtering and returning `distance`. For example, score `0.55` is cosine `0.10`, so it no longer passes a `0.50` threshold. No re-embedding is needed. |
| Corrupt external-parser manifests | [main manifest reader](https://github.com/HKUDS/LightRAG/blob/640b3b045a1411647fea3a951a9c7850d84cdcf5/lightrag/parser/external/_manifest.py) | Invalid UTF-8, a non-object critical-file field, or infinite sizes invalidate the bundle cache instead of trapping every retry in the same parse failure. |

The OpenSearch change intentionally alters result eligibility and reported
similarity. Deployments that tuned thresholds against the incorrectly scaled
score should re-evaluate their threshold using the same retrieval cases.
Deletion failures now surface to callers rather than claiming success; retry
through the existing journaled purge path. No stored data is rewritten here.

## Adopted breaking changes

- **Durable configuration and embedding identity:** independent JSON, PostgreSQL,
  MongoDB, or OpenSearch metadata container; deployment anchor; atomic identity
  claims; pre-vector-startup model/dimension/input-policy checks; positive legacy
  adoption probes; offline configuration migration and verified rebuild integration.
  The metadata schema is OntoRAG-specific. See [configuration migration](ConfigurationMigration158.md).
- **Authentication:** `/health` is the default whitelist, Ollama routes respect
  configured authentication, and both WebUI entries use account login on protected
  deployments. Old browser API keys are removed. See [authentication migration](AuthMigration158.md).
- **Query errors:** failed library queries raise; REST returns 500 before streaming
  starts or an error event afterward; empty retrieval stays valid. Non-streaming
  reasoning-only answers are rejected and not cached. See [query migration](QueryMigration158.md).
- **Runtime:** Python 3.11 minimum; new chunk settings require at least 64 tokens;
  older persisted snapshots remain resumable; `$` workspace prefixes are reserved.
  See [runtime migration](RuntimeMigration158.md).

## Additional query compatibility ports

The reviewed post-release main snapshot supplies configurable keyword JSON mode
(`auto`, `json_object`, `none`), a one-time fallback for unsupported format
constraints, and recovery of repeated/numbered keyword JSON responses. OntoRAG
also excludes non-request HTTP statuses and built-in transport exceptions from
fallback eligibility. See [query migration](QueryMigration158.md#keyword-provider-compatibility).

## Remaining upstream work

The fork is not release-equivalent. The following work remains independent of the
adopted breaking changes:

1. Administrative graph serialization, deletion cache re-extraction, additional
   tracking/cache repair tools, and folding the separate cache-clear endpoint into
   destructive clear. Preserve existing purge proofs and journals while porting.
2. Per-vector-container provenance markers and ownership collision guards, Milvus
   offloading/loading/index migration, and safe OpenSearch missing-index recovery.
   Configuration baselines protect declared model changes; they do not certify
   arbitrary out-of-band replacement of vector data with the same declared model.
3. Provider timeouts and current-main Unicode streaming and
   provider history/token-accounting fixes.
4. PostgreSQL setup defaults, Redis/AGE deprecation, and unrelated UI keyboard fixes.

## Opportunities from Awesome-Graph-Engineering

The five proposals below now have opt-in implementations, regression tests and
usage documentation in [GraphEngineering.md](GraphEngineering.md). Their acceptance
criteria remain evaluation targets: offline tests do not establish corpus-quality
gains. In particular, taxonomy feedback is a classifier API, traces are bounded
process-local diagnostics, and path ranking uses explicit lexical coverage.

### 1. Enforce ontology rules before persistence

The collection's **Ontology Engineering** section makes semantic constraints a
useful design target. OntoRAG already has pinned YAGO classes, candidate retrieval,
neighbor voting, and a supervised prior, but its document-taxonomy ingestion
integration is still planned in [GraphAndRagArchitecture §5](GraphAndRagArchitecture.md#5-yago-taxonomy-layer-planned).
Document categories and entity types are different concepts; a document class
must not automatically become the type of every entity mentioned in it.

Use upstream's optional `kg_extraction_validator` as the integration seam for
entity/relation rules. Port both fresh extraction and cached deletion rebuild
paths; otherwise deleting one document can resurrect records rejected during
ingestion. Run validation before core multimodal entity injection. Filter
relation endpoints together with rejected entities, since merge can materialize
an endpoint as an `UNKNOWN` node. Preserve source IDs, record rejection reasons,
and fail the chunk when validation itself fails.

**Acceptance:** invalid types/relations never reach graph or vector writes;
legitimate image/table/equation nodes survive; cache replay has identical policy;
empty valid extractions still write empty recovery anchors. Measure rejection
precision on labelled examples before making enforcement the default.

### 2. Make execution state inspectable without replacing the scheduler

The collection's **State Management** section is directly relevant to pipeline
recovery. OntoRAG already has a workspace mailbox, durable document status,
write-ahead anchors, and a purge journal. Add a structured operation trace around
those boundaries: operation ID, document ID, stage, attempt, dependency,
start/end time, and failure category. Keep document content and credentials out
of traces. The durable stores remain authoritative; telemetry must not become a
second scheduler.

**Acceptance:** an interrupted ingest or purge can be explained and retried
without duplicate contributions. Failure-injection tests cover each stage,
manual retry remains one attempt per request, and telemetry failure cannot block
ingestion. Start with these tests before considering a workflow framework.

### 3. Evaluate graph evidence, not just final answer text

The collection lists **GraphRAG-Bench** and separates model, individual-agent,
and system-level evaluation. Apply that separation to
`ontorag/evaluation/retrieval_benchmark.py`, which already reports retrieval
ranking, latency, answer-substring and reference metrics.

Add labelled cases for two-hop evidence, contradictory revisions, unsupported
claims, taxonomy filtering, and visual-to-text grounding. Score whether the
returned evidence contains every required supporting chunk/path, whether cited
chunks actually support the answer, and whether unsupported questions abstain.
Evaluate the same corpus across `naive`, `local`, `global`, `hybrid`, and `mix`,
then ablate taxonomy enrichment, lexical fusion, neighboring chunks and visual
reranking one at a time. Keep candidate budgets and model settings fixed.

**Acceptance:** report evidence precision/recall, answer correctness, p95 latency,
and metered cost together; require an agreed quality gain within latency/cost
budgets before promoting a strategy. The collection is a source of benchmark
candidates, not evidence that OntoRAG already achieves their scores.

### 4. Add bounded graph expansion with source-backed paths

The collection's context-engineering and graph-retrieval references motivate a
controlled experiment: start from retrieved entities, expand a small number of
hops, then rerank paths with their supporting chunks. Implement behind an
explicit query option in `operate.py`, using batch graph reads and the existing
token budget. Apply workspace and document filters before context assembly.

**Acceptance:** multi-hop evidence recall improves on the evaluation above without
flooding context with high-degree hubs. Cap hops, candidates, graph calls and
time; fall back to ordinary retrieval if the budget is exhausted. Use authoritative
chunk tracking for provenance, not truncated graph `source_id` alone.

### 5. Treat corrections as versioned evidence

The collection's memory and system-evolution categories suggest a feedback loop
for the existing `NaiveBayesClassPrior` and `classify_detailed()` unmatched names.
Persist explicit confirmed assignments separately from inferred categories;
version the working vocabulary and prior; expose proposed new classes for review.
Do not train the prior on its own unreviewed predictions.

**Acceptance:** corrections survive re-ingestion, revoked labels stop influencing
the next fitted prior, and vocabulary/prior rollback reproduces earlier decisions.
Measure classification accuracy and skipped LLM calls on a held-out corpus.

Suggested order: establish evaluation cases, port the validation seam and taxonomy
integration, then add traces and bounded retrieval experiments. A multi-agent
runtime is not a prerequisite for any of these improvements.

## Validation

The subsequent graph-engineering extensions passed **8,401 backend tests**;
see [implementation and verification](GraphEngineering.md#verification).

See [UpgradeLightRAG158.md](UpgradeLightRAG158.md) for the combined migration
checks. The initial compatible patch passed 909 tests before the breaking-change
work. Database tests use mocks; live deployment migration and corpus accuracy
have not been measured.
