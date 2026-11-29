# Reviewed taxonomy feedback

`TaxonomyFeedbackStore` gives the existing `DocumentClassifier` an opt-in,
persistent correction loop. A human confirmation overrides future inference for
that document ID. Model predictions and unmatched class proposals remain separate
from confirmations and never enter training automatically.

Use a stable ID for each document version. If the source content changes, use a
new ID; a confirmation is a decision about the version the reviewer saw.

## Use the complete loop

```python
from pathlib import Path

from ontorag.taxonomy import DocumentClassifier, TaxonomyFeedbackStore

# One local file per workspace. Store only content approved for this workspace.
feedback = TaxonomyFeedbackStore(Path(working_dir) / workspace / "taxonomy-feedback.json")

# Bootstrap once, using the selected working vocabulary from the taxonomy index.
feedback.set_vocabulary(
    {"http://schema.org/SoftwareApplication": "Software application",
     "http://schema.org/Product": "Product"},
    reviewer="reviewer-1",
)
baseline = feedback.publish_snapshot(reviewer="reviewer-1")

classifier = DocumentClassifier(
    vector_storage=class_vector_storage,
    llm_func=llm_func,
    feedback_store=feedback,
)
result = await classifier.classify_detailed(document_text, document_id=document_id)

# After a person has reviewed the document and chosen its correct labels:
feedback.confirm(
    document_id,
    document_text,
    [{"iri": "http://schema.org/Product"}],
    reviewer="reviewer-1",
)
corrected = await classifier.classify_detailed(document_text, document_id=document_id)
assert corrected.source == "confirmed"
assert corrected.llm_called is False

# Retraining is explicit. Only currently confirmed assignments train this prior.
release = feedback.publish_snapshot(reviewer="reviewer-1")

# Revocation immediately removes the override. Publish to remove its training
# contribution from the active prior as well.
feedback.revoke(document_id, reviewer="reviewer-1", reason="Review withdrawn")
feedback.publish_snapshot(reviewer="reviewer-1")

# Restore the exact earlier vocabulary and prior counts; no retraining occurs.
feedback.activate_snapshot(baseline, reviewer="reviewer-1")
```

The classifier reads the active snapshot on each call. Existing instances see
newly published releases and rollbacks without reconstruction. An explicit
`prior=` and `feedback_store=` cannot be combined: the active snapshot owns its
prior. Calls without feedback retain the existing classifier API and behavior.
Feedback mode requires `document_id=` and a published snapshot. Storage errors
propagate; an unsaved decision must not appear durable. Blocking file operations
inside classification run through `asyncio.to_thread`; callers using the store's
synchronous review/publish methods from an async server should offload them too.

## Review new class proposals

Unmatched names become deduplicated proposals in
`feedback.inspect()["proposals"]`, with the source document IDs and a `pending`,
`accepted`, or `rejected` status. Repeated predictions do not reopen rejected
proposals. To accept a proposal, assign its reviewed IRI:

```python
feedback.review_proposal(proposal_id, reviewer="reviewer-1", iri="example:Robotics")
feedback.publish_snapshot(reviewer="reviewer-1")
# Or reject it:
# feedback.review_proposal(proposal_id, reviewer="reviewer-1")
```

Accepting a class changes the staged vocabulary; it does **not** confirm the
documents that suggested it. Confirm each document explicitly after review.
Mapping a proposal to an existing IRI preserves that class's canonical label.
Publish activates vocabulary edits. Keep the vector class index synchronized
with the published vocabulary using the existing indexing APIs; new classes need
graph metadata and index entries before vector retrieval can discover them.
Confirmed examples can also introduce those classes through the supervised prior.

## Audit and rollback semantics

Every mutation has a monotonically increasing revision in `history`.
Confirmation history records the assignments, reviewer reference and source text
hash. Current confirmations retain training text; inference records contain only
assignments, unmatched names and the snapshot used. These are separate maps, so
inference cannot replace a correction. A correction committed while a model call
is running wins when that inference is persisted.

Each immutable snapshot stores the reviewed vocabulary, the exact serialized
Naive Bayes prior, its training fingerprint and the contributing document review
revisions. Uncategorized confirmations do not train the prior. Labels excluded
from the staged vocabulary are omitted from the next fit. Current human decisions
remain authoritative, even if a rollback selects a vocabulary that predates them.

Rollback restores a vocabulary/prior pair and records a new activation event.
It does not resurrect revoked confirmations or erase subsequent review history.
An older snapshot may intentionally contain a now-revoked example's learned
counts; publish a new snapshot to train from the current confirmed set. Exact
prior probabilities are reproducible after rollback. Reproducing an entire LLM
classification additionally requires the same vector index, model and inference
configuration; this store does not version those external components.

## Persistence boundary

The implementation uses standard-library POSIX file locking, an fsynced temporary
file, atomic replacement and directory fsync. Independent instances on one host
serialize transactions using a separate lock file. A failed write before replace
leaves the previous complete state intact; a directory-fsync error after replace
is reported even though the new state may already be visible. Corrupt or unknown
schemas fail closed rather than resetting feedback.

Use local filesystems with working POSIX locks. This is a small-workspace store,
not a multi-host service: transactions read/write the complete state and snapshots
accumulate. It adds no dependencies and does not change ingestion or REST routes.
Applications opt in through the exported classifier/store API; access control and
the human review UI remain the caller's responsibility. The `reviewer` argument
is an audit reference, not authentication. Do not store secrets or unapproved
personal content in training text or reviewer references.
