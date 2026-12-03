# Agent-managed custom ontology

User requirements: extend missing ontology concepts, connections and hierarchies;
model-discovered additions require review; authoring and review are agent operations.
Prioritize these improvements before resuming the LightRAG refresh.

## Design

Use a workspace-scoped SQLite registry (stdlib) for a small domain ontology.
Keep YAGO immutable. Classes have stable IDs, labels, descriptions, aliases,
entity/document scope and parent IDs. Predicate schemas connect entity-class IDs;
they do not create factual graph edges. Multiple inheritance is allowed; cycles,
unknown parents, ambiguous aliases and cross-scope parents are refused.

Agents propose an additive batch with cited chunk IDs and verbatim quotes. A
separate reviewer identity explicitly accepts or rejects it with a rationale.
Acceptance resolves cited chunks through the workspace's storage and verifies
quotes; absent or changed evidence refuses acceptance. This proves attribution,
not semantic truth: the review agent must still assess meaning. Caller-supplied
agent IDs are audit identities, not authentication or proof of model independence.

Every proposal records its base revision. Acceptance uses optimistic concurrency
and a database transaction; a stale proposal must be re-proposed. Accepting a
batch publishes and activates an immutable content-addressed snapshot atomically.
Rollback activates an earlier snapshot and increments the revision, invalidating
stale proposals. Rejection never changes the active vocabulary.

A pinned snapshot provides extraction guidance and a filter compatible with
kg_extraction_validator. Type and predicate aliases resolve deterministically;
relations may inherit domain/range rules from ancestor classes. The filter never
rewrites provenance or injects graph records. Document classes export as YagoClass
records for the existing classifier/index infrastructure in a separate taxonomy
store. Loading a snapshot does not rebuild old graphs or hot-swap a running RAG.

An agent term-coverage report identifies unresolved/ambiguous vocabulary terms.
It does not claim that a query is answerable or that a document supports a claim.
No automatic LLM calls, new model credentials, NVIDIA service, human UI or SQL
execution. Agent tooling calls the SDK; the host controls authorization.

## Validation

Tests use synthetic chunks and temporary databases: unreviewed isolation,
independent review, evidence mismatch, stale concurrent proposals, cyclic and
cross-scope hierarchies, alias collisions, workspace isolation, rollback, source
failure/cancellation, inherited rules, unchanged extraction provenance, document
class export and term coverage. Existing extraction/feedback tests must pass.
