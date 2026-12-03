# Agent-managed custom ontologies

`ontorag.custom_ontology` provides a workspace-scoped registry for extending a
missing vocabulary or hierarchy. It borrows architectural ideas, not code, from
[NVIDIA Auto Ontology](AutoOntologyReview.md). It does not modify YAGO or add a
runtime dependency.

An agent proposes classes and relation schemas. A separate agent reviews the
meaning and evidence, then explicitly accepts or rejects the proposal. Until
acceptance, nothing changes in the active ontology. Acceptance publishes an
immutable snapshot. There is no human review UI. The registry itself makes no
model calls; the optional `OntologyAgentWorkflow` below orchestrates proposing
and reviewing through the async model callables authorized by your host.

## Explicit registry operations

```python
from ontorag.custom_ontology import (
    OntologyClass, OntologyEvidence, OntologyRegistry, OntologyRelation,
)

registry = OntologyRegistry("./rag_storage/domain-ontology.sqlite", workspace="lab")
state = registry.inspect()
proposal_id = registry.propose(
    agent_id="ontology-proposer",
    expected_revision=state["revision"],
    rationale="The source introduces sensors and measured quantities absent from the vocabulary.",
    classes=[
        OntologyClass("urn:ontorag:sensor", "Sensor", "A device that measures a quantity."),
        OntologyClass(
            "urn:ontorag:thermal-sensor", "Thermal sensor", "A sensor for temperature.",
            parents=("urn:ontorag:sensor",), aliases=("Temperature sensor",),
        ),
        OntologyClass("urn:ontorag:temperature", "Temperature", "A thermal quantity."),
    ],
    relations=[OntologyRelation(
        "urn:ontorag:measures", "measures", "A sensor measures a quantity.",
        domain="urn:ontorag:sensor", range="urn:ontorag:temperature",
    )],
    evidence=[OntologyEvidence("actual-chunk-id", "A thermal sensor measures temperature.")],
)
```

The chunk ID and quote above are illustrative. The reviewer must read the actual
sources, inspect the proposed definitions and existing vocabulary, check whether
synonyms already cover the concept, and assess every proposed parent and relation.
Use `registry.inspect()["proposals"][proposal_id]` to obtain the candidate and
citations. A source can motivate an ontology schema without proving every
possible factual edge allowed by that schema.

```python
# In a separate review-agent operation, after reviewing semantics:
snapshot_id = await registry.review(
    proposal_id,
    agent_id="ontology-reviewer",
    decision="accept",              # or "reject", which needs no storage reads
    rationale="Definitions and parent links are supported; no existing alias covers them.",
    chunk_storage=rag.text_chunks,   # initialized storage whose workspace is "lab"
)
```

Acceptance fetches cited chunks using `get_by_ids`, requires each quote to be
present literally, records source-content hashes and rechecks the base revision
inside the publication transaction. Missing sources, wrong workspaces, changed
quotes, failed reads and cancellation cannot publish. A concurrent acceptance or
rollback invalidates stale proposals; inspect the new state and propose again.
Quotation checks do **not** establish semantic entailment: the reviewer agent's
assessment remains necessary.

Agent IDs and review rationales are audit fields supplied by your host. Distinct
IDs are enforced, but they are not authentication or proof of independent model
execution. The host must restrict access to the registry and source stores and
run the two agent operations separately. Model output must never choose tools,
filesystem paths or credentials outside that host's authorization.

## Run the proposing and reviewing agents

`ontorag.ontology_agents` adds an awaited, two-stage workflow. The host chooses
which gaps and chunks to investigate; the models cannot select additional source
IDs or invoke tools. It accepts the same async callable interface as OntoRAG's
existing model roles:

```python
from ontorag.ontology_agents import OntologyAgentWorkflow, OntologyAgentLimits

# registry and the initialized rag must use the same workspace.
workflow = OntologyAgentWorkflow(
    registry,
    rag.text_chunks,
    propose_llm=rag.role_llm_funcs["extract"],
    review_llm=rag.role_llm_funcs["query"],
    limits=OntologyAgentLimits(max_chunks=8, phase_timeout=120),
)

draft = await workflow.draft(
    gaps=["Thermal sensor", "measures"],
    chunk_ids=["actual-authorized-chunk-id"],
    scope="entity",
)
if draft["status"] == "pending":
    result = await workflow.review(draft["proposal_id"])
    # accepted -> snapshot_id; rejected -> no publication
# Alternatively, await workflow.run(...) performs both phases explicitly.
```

The two callables may use the same model, but receive separate calls and system
prompts. They must accept `prompt`, `system_prompt` and `stream=False`, and return
JSON text. They receive the selected source text, so choose model routes allowed
for that data. This module adds no credentials, runtime roles or model dependency.
The role wrappers retain OntoRAG's queue controls. Configure provider token limits
on those callables; character and timeout budgets do not meter model cost.

The proposer receives the active ontology, historically reserved IDs, gaps and
complete selected chunks. It must return `classes`, `relations`, `evidence` and
`rationale`. Each citation contains `chunk_id`, an exact `quote` and `supports`
listing the new definition IDs it supports. Every added definition needs at least
one citation. Cycles, scope changes, duplicate aliases, reused IDs, unknown
parents and invalid relation endpoints are rejected by deterministic validation.
No justified additions may be returned as three empty lists with a rationale;
that `no_change` outcome creates no proposal and skips the reviewer.

The reviewer receives the current ontology, additions, per-definition citations
and complete cited chunks. It must return exactly one `accept` or `reject`
judgment and rationale for every added ID, plus an overall rationale. It does not
receive the author's rationale. A single rejection rejects the whole batch.
Unknown fields, malformed JSON, duplicate keys and missing judgments are errors;
the workflow does not attempt to repair model output or guess a decision.

Acceptance re-reads the cited sources and compares full-content hashes with the
text the reviewer saw. Changed context blocks publication even when the literal
quote survives. This checks freshness at the final read, not an atomic transaction
across the chunk store and SQLite registry. The registry also checks the ontology
revision inside its publication transaction. Source matching cannot establish
semantic correctness, and separate prompts do not prove independence or immunity
to prompt injection. Evaluate reviewer quality on your domain before deployment.

The defaults bound each phase to 16 distinct chunks, 32 gaps, 32 additions, 64
citations, 32,000 source characters, 80,000 prompt characters including the system
prompt, 64,000 response characters and a 120-second async timeout. Oversized
contexts are refused, never silently truncated. Each phase invokes its model
callable at most once; provider adapters may implement their own retries. These
are application limits, not hard CPU or memory isolation.

A failed review leaves a durable pending proposal. Resume it without redrafting:

```python
from ontorag.ontology_agents import OntologyAgentReviewError

try:
    result = await workflow.run(gaps=["Thermal sensor"], chunk_ids=["actual-chunk-id"])
except OntologyAgentReviewError as error:
    pending_id = error.proposal_id
    # Inspect error.__cause__, resolve the failure, then later:
    # result = await workflow.review(pending_id)
```

Cancellation propagates normally; pending proposals remain available through
`registry.inspect()`. If another publication changed the base revision, review
refuses the stale candidate: propose again against the current vocabulary.

For document categories, pass `scope="document"` and a classifier's nonempty
`classify_detailed(...).unmatched_names` with the associated authorized chunks.
Document proposals cannot add entity classes or relation schemas. Exact gaps
from `snapshot.term_coverage(...)` can also seed investigation, but a gap is not
proof that a new definition is warranted. There is no background discovery loop,
ingestion trigger or live policy swap; the host explicitly schedules this work
and deploys a reviewed snapshot as described below.

## Use a reviewed snapshot for extraction

```python
snapshot = registry.snapshot()
rag = OntoRAG(
    # ...your normal storage/model configuration...
    workspace="lab",
    kg_extraction_validator=snapshot.extraction_policy(),
    addon_params={"entity_types_guidance": snapshot.extraction_guidance()},
)
await rag.initialize_storages()
```

This is opt-in, strict validation: include **all** entity classes and relation
schemas intended for this deployment. Unknown types, unknown relation keywords
and invalid domain/range combinations are removed. A document-only or empty
ontology refuses to supply an extraction policy rather than silently rejecting
every semantic entity. Core-generated multimodal nodes still enter after the
validator, as in the existing OntologyPolicy contract.

Aliases and type names match case-insensitively, with Unicode normalization and
whitespace folding. Ambiguous aliases are refused within each scope. Parent
rules apply to descendant types; `symmetric=True` explicitly permits the reverse
orientation. Relation keywords follow the existing comma-separated extraction
contract: a matching allowed keyword can admit a record. This is schema filtering,
not relation entailment or a conversion to a directed property graph. OntoRAG's
stored graph remains undirected.

The adapter only returns subsets. It does not rename graph entities, canonicalize
stored aliases, rewrite descriptions, change source IDs, create factual edges or
mutate existing chunks. Fresh extraction and cached rebuild use the existing
validator seam. An older graph is not retroactively cleaned when a new snapshot
is published. Policy-incompatible rebuilds still fail closed through OntoRAG's
existing purge contract.

Keep the snapshot for the lifetime of a RAG instance. New publications do not
hot-swap it. Record the snapshot ID with deployment/evaluation configuration and
use controlled re-ingestion or the existing repair workflow when policy changes.
If you already have a custom validator, explicitly compose its subset filtering;
passing this adapter replaces, rather than automatically combines, that hook.

## Document classes and existing YAGO classes

Use `scope="document"` for document categories. Parents must share the child's
scope; document types must not become the types of all entities they mention.
`document_classes()` returns the existing `YagoClass` record shape:

```python
from ontorag.taxonomy.graph_loader import load_taxonomy_to_graph
from ontorag.taxonomy.class_index import build_class_index

classes = snapshot.document_classes()
# Supply separate taxonomy graph/vector stores scoped to this snapshot ID.
await load_taxonomy_to_graph(
    classes, taxonomy_graph, source_id=f"ontology:{snapshot.snapshot_id}"
)
await build_class_index([c.iri for c in classes], taxonomy_graph, taxonomy_vectors)
# Pass taxonomy_vectors to the existing DocumentClassifier.
```

Use a new taxonomy storage namespace for each snapshot; loading fewer classes
into an existing index does not delete its old entries. Never load this schema
into the factual document KG. The loader now accepts explicit provenance so
custom classes are not falsely attributed to YAGO.

To extend an existing selected YAGO vocabulary, pass `base_classes` when creating
the registry for the first time. Convert the selected YagoClass records to
OntologyClass records with their IRIs, labels, descriptions, parent IDs and chosen
scope. Include the complete parent closure. Importing this base is trusted
provisioning, not a bypass for model-generated additions. Reopening with a
different base is rejected. New custom IDs must use `urn:ontorag:`; published IDs
cannot be reassigned, including after rollback. Current proposals are additive;
changing or deleting definitions requires a future explicit migration design.

## Find gaps and roll back

```python
report = snapshot.term_coverage(["Temperature sensor", "Calibration procedure"])
# report: snapshot_id, mapped term -> IRI, and unmapped terms.
# Use scope="document" or scope="relation" for those vocabularies.

registry.activate_snapshot(
    previous_snapshot_id,
    agent_id="ontology-reviewer",
    rationale="Rollback after evaluation regression",
    expected_revision=registry.inspect()["revision"],
)
```

Coverage is exact vocabulary resolution, not semantic retrieval, answerability,
or confidence. An unresolved term is a prompt for agent investigation, not proof
that a new class is needed. Rollback activates an existing immutable snapshot and
increments the revision without erasing proposals or review history. It does not
undo graph writes or refit taxonomy priors.

SQLite transactions serialize local writers, and revision checks prevent lost
updates. Use a local filesystem and one registry location per deployment;
workspaces are distinct records, not an authorization boundary. History retains
source quotations and review rationale: apply the same access and retention
policy as document content. The registry is intended for modest domain overlays,
not millions of classes or a distributed ontology service. No live stores were
migrated while implementing this feature.

## Verification

On 2026-12-03, the registry and agent workflow suites plus existing extraction and YAGO suites
passed **447 tests** on Python 3.13 with `PYTHON_DOTENV_DISABLED=1`. Tests cover
source/read failure, cancellation, concurrent acceptance/rejection, stale revision
checks, rollback identity reservation, actual extraction invocation and taxonomy
index export. Agent tests also cover per-definition review, strict model output,
source-context changes, budgets, timeouts and resumable provider failures. Ruff lint and formatting checks passed. Sources and model responses
were synthetic; no live corpus-quality or model-review accuracy claim is made.
