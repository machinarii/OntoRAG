# Ontology proposing and reviewing workflow

Continuation of the agent-managed registry design, authorized by the user's
“continue building” instruction. The previous registry API remains available;
this extension supplies the actual model invocations without a human review UI.

## Inputs and outputs

The host passes an initialized workspace chunk store, registry, two async model
callables, investigation gaps and authorized chunk IDs. Entity scope permits
classes, parent links and relation schemas; document scope permits document
classes only. No new provider dependency, credentials or static LLM roles.

`draft()` reads a pinned base revision and complete selected chunks, invokes the
proposer once, validates strict JSON and exact citations for every definition,
then stores a pending proposal. Empty proposals return `no_change` without a
write. `review()` reads the durable candidate and source context, invokes a
separate reviewer prompt, and requires a judgment for every new ID. Any rejected
definition rejects the batch. Acceptance publishes an immutable registry snapshot.
`run()` explicitly awaits both phases; it does not schedule background work.

## Publication and failure boundaries

Existing registry DAG, alias, domain/range, historical ID and revision checks
remain authoritative. Optional per-definition evidence is stored in the proposal.
The review path compares the full source hashes it saw against the final source
read, not just the quoted substring. This is not a cross-store transaction.

An invalid draft writes nothing. Invalid or failed review leaves a pending
proposal. `OntologyAgentReviewError.proposal_id` identifies a failed `run()` for
resuming review; cancellation propagates normally. Changed base revisions require
a fresh proposal. Accepted snapshots never hot-swap a running extraction policy.

## Limits and trust

Each phase bounds definitions, citations, source chunks, context characters and
response characters, and uses an async timeout. The host configures provider
output-token limits and retries. Agent IDs are audit labels, not authentication.
Source text and all model metadata are untrusted JSON data; models cannot choose
tools, registry paths or additional source chunks. Deterministic citation checks
do not establish entailment, and prompts alone cannot ensure semantic independence
or prevent prompt injection. Offline domain evaluations remain necessary.

## Validation

Synthetic async models exercise pending/accepted/rejected transitions, individual
judgments, hierarchies and relations, document scope, stale revisions, source
context changes, malformed output, budgets, timeout/cancellation and retry. An
integration test uses existing OntoRAG role wrappers and its actual local chunk
store. Existing extraction, registry and YAGO suites remain regression coverage.
No live model or private-corpus quality claim is made.
