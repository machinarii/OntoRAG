# NVIDIA Auto Ontology and OntoRAG

Reviewed 2026-12-03 against NVIDIA `auto-ontology` commit
[`d5217e0dc3326d1e8cb816068284c2fc561a5d88`](https://github.com/NVIDIA/auto-ontology/tree/d5217e0dc3326d1e8cb816068284c2fc561a5d88).
The code was cloned outside OntoRAG for inspection. No NVIDIA code, service,
model, MCP server or dependency was installed or embedded.

## What the repository actually provides

The current project is primarily a semantic layer for structured-data analytics.
It builds business terms from catalog/schema metadata, attaches physical column
mappings and relationships, retrieves that context, and supports SQL workflows.
Its README also emphasizes expert certification and evaluation. This is more
specific than the social-media description of automatically connecting arbitrary
pieces of data. The repository also contains a separate conversation semantic
pipeline with claim/edge evidence verification; that is useful prior art for
OntoRAG's document evidence, but is not an interchangeable ingestion engine.

Source paths below are relative to the reviewed commit, not promises about future
upstream interfaces:

| Mechanism inspected | Source | Implication for OntoRAG |
|---|---|---|
| Structured proposals separate from sanitized concepts | [`semantic/models.py`](https://github.com/NVIDIA/auto-ontology/blob/d5217e0dc3326d1e8cb816068284c2fc561a5d88/auto_ontology/semantic/models.py), [`semantic/term_extractor.py`](https://github.com/NVIDIA/auto-ontology/blob/d5217e0dc3326d1e8cb816068284c2fc561a5d88/auto_ontology/semantic/term_extractor.py) | Keep proposed types out of the active schema; reject invalid references before publication. The sanitizer's physical-column allowlist cannot be copied directly to document entities. |
| Compilation with explicit per-table failure and commit ordering | [`semantic/pipeline.py`](https://github.com/NVIDIA/auto-ontology/blob/d5217e0dc3326d1e8cb816068284c2fc561a5d88/auto_ontology/semantic/pipeline.py) | Publish ontology changes atomically; preserve OntoRAG's own ingestion reservations, anchors and purge journals. |
| Query entity coverage | [`retrieval/entity_coverage/pipeline.py`](https://github.com/NVIDIA/auto-ontology/blob/d5217e0dc3326d1e8cb816068284c2fc561a5d88/auto_ontology/retrieval/entity_coverage/pipeline.py), [`agents/coverage.py`](https://github.com/NVIDIA/auto-ontology/blob/d5217e0dc3326d1e8cb816068284c2fc561a5d88/auto_ontology/retrieval/entity_coverage/agents/coverage.py) | Surface missing vocabulary to an agent, but do not equate matched concepts with sufficient evidence to answer. Its database sample-value and distance logic needs a different document-evidence implementation here. |
| Source-conditioned verification | [`conversations/semantic/verify.py`](https://github.com/NVIDIA/auto-ontology/blob/d5217e0dc3326d1e8cb816068284c2fc561a5d88/auto_ontology/conversations/semantic/verify.py) | Review additions against cited sources. Missing/unchecked evidence must stay distinct from supported evidence. Verbatim quote checks establish attribution, not semantic entailment. |
| Model interchange and conflict handling | [`dal/model_interchange.py`](https://github.com/NVIDIA/auto-ontology/blob/d5217e0dc3326d1e8cb816068284c2fc561a5d88/auto_ontology/dal/model_interchange.py) | Use stable IDs, revisions and immutable snapshots. OntoRAG's new snapshot export is its own format; it is not an Ossie-compatible importer. |

## Implemented first: an agent-managed ontology overlay

[CustomOntology.md](CustomOntology.md) documents the implemented SDK. It adds:

- Custom entity classes and document classes with separate scopes, aliases and
  multiple-inheritance hierarchies. Existing classes can be supplied as an
  immutable base. The pinned YAGO files remain unchanged.
- Named relation schemas with domain/range classes and explicit symmetry. Domain
  and range constraints apply to descendants as well as the named classes.
- Source-cited proposals, separate agent review, deterministic validation, atomic
  publication, revision conflicts, audit history and snapshot rollback.
- Pinned extraction guidance and a provenance-preserving extraction filter.
  Document classes reuse the taxonomy graph/index interfaces with custom source
  attribution. Exact term coverage tells an agent what vocabulary is missing.

The user chose review before adoption, with agents doing the authoring and review.
There is no human review UI and no automatic self-approval. The optional
`OntologyAgentWorkflow` now makes separate proposing and reviewing model calls,
checks evidence for every definition and leaves failed reviews pending for retry.
The host supplies authorized callables, source chunks and scheduling. Accepted
snapshots do not hot-swap an existing RAG instance.

## Follow-on opportunities

1. **Evidence adequacy at query time.** Evaluate each requested concept and required
   relationship against retained chunks/paths after reranking and truncation.
   Distinguish absent vocabulary, missing evidence and contradictory evidence.
   Use existing `data.evidence_paths` and GraphEvidenceEvaluation labels. Do not
   use ontology coverage alone to claim answerability or force abstention.
2. **Schedule discovery from failed reconciliation.** The implemented workflow
   accepts gaps such as classifier `unmatched_names`, alongside source chunks and
   the current snapshot, with bounded contexts and separate review. A future
   ingestion integration can accumulate repeated gaps and select batches. Keep
   authorization, provider cost controls and deployment of reviewed snapshots in
   the host; evaluate semantic review quality before enabling background runs.
3. **Evidence verification for individual graph facts.** Extend evaluation first,
   then validate extraction claims against source spans. Reuse the same policy on
   cached rebuilds; preserve full_entities/full_relations recovery anchors. A valid
   ontology relation alone is never proof of a particular factual edge.
4. **Federated structured queries.** If database analytics becomes a requirement,
   consider a separately deployed Auto Ontology service behind a narrow broker
   interface. Keep its physical mappings and SQL permissions separate from
   OntoRAG's document KG. This is not needed to author document ontologies.

## Why no runtime dependency

NVIDIA publishes the reviewed project under Apache-2.0. Its package manifest
requires Python >=3.12,<3.14, numerous database connectors, LangChain, a Git-based
Ossie converter and a separate service/database stack. OntoRAG supports Python
3.11+ and has its own graph stores, role-specific model routing and recovery
contracts. Direct installation would add conflicting lifecycle and dependency
requirements without supplying the document integration automatically.

The code can send database metadata, values and query/conversation context to
configured models and execute database queries through connectors. Any future
service trial needs its own credentials/data-access assessment and broker route;
no deployment was performed during this review. No upstream benchmark result is
claimed as an OntoRAG quality improvement. Offline tests establish implementation
behavior, not accuracy on a user's corpus.
