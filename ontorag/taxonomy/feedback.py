"""Reviewed taxonomy feedback and reproducible vocabulary/prior releases.

Local POSIX store: every transaction locks a separate lock file, reads the
latest state and atomically replaces the JSON file. Use one path per workspace.
This is intended for modest feedback collections, not a distributed database.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ontorag.taxonomy.constants import UNCATEGORIZED_IRI
from ontorag.taxonomy.supervised import NaiveBayesClassPrior


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


class TaxonomyFeedbackStore:
    """Explicit confirmations are authoritative; predictions never train.

    Mutators return monotonic revision IDs. ``publish_snapshot`` fits a prior
    using only currently confirmed documents and activates it with the working
    vocabulary. ``activate_snapshot`` restores that exact pair without changing
    current corrections or their history. I/O failures propagate: a correction
    must never appear saved when it is not durable.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[dict[str, Any]]:
        # Imported here so taxonomy/classifier remains importable on non-POSIX
        # hosts when the optional local feedback store is not used.
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(self.path.suffix + ".lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            if self.path.exists():
                state = json.loads(self.path.read_text(encoding="utf-8"))
                if state.get("schema") != 1:
                    raise ValueError("Unsupported taxonomy feedback schema")
            else:
                state = {
                    "schema": 1,
                    "revision": 0,
                    "history": [],
                    "confirmed": {},
                    "inferred": {},
                    "proposals": {},
                    "vocabulary": {},
                    "snapshots": {},
                    "active_snapshot": None,
                }
            yield state
            if write:
                fd, name = tempfile.mkstemp(dir=self.path.parent, prefix=".feedback-")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as out:
                        json.dump(state, out, ensure_ascii=False, allow_nan=False)
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(name, self.path)
                    directory = os.open(self.path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                finally:
                    if os.path.exists(name):
                        os.unlink(name)

    @staticmethod
    def _event(state: dict[str, Any], kind: str, **details: Any) -> int:
        state["revision"] += 1
        state["history"].append(
            {"revision": state["revision"], "kind": kind, **copy.deepcopy(details)}
        )
        return state["revision"]

    def inspect(self) -> dict[str, Any]:
        """Return a detached audit view, including history and review proposals."""
        with self._transaction() as state:
            return copy.deepcopy(state)

    def set_vocabulary(self, vocabulary: dict[str, str], *, reviewer: str) -> int:
        """Stage an explicitly reviewed IRI → label vocabulary for next publish."""
        if not reviewer.strip() or not vocabulary:
            raise ValueError("A reviewer and nonempty vocabulary are required")
        if any(
            not isinstance(iri, str)
            or not iri.strip()
            or not isinstance(label, str)
            or not label.strip()
            for iri, label in vocabulary.items()
        ):
            raise ValueError("Vocabulary requires nonempty string IRIs and labels")
        with self._transaction(write=True) as state:
            state["vocabulary"] = dict(vocabulary)
            return self._event(
                state, "vocabulary", vocabulary=vocabulary, reviewer=reviewer
            )

    def confirm(
        self,
        document_id: str,
        text: str,
        assignments: list[dict[str, Any]],
        *,
        reviewer: str,
    ) -> int:
        """Replace a document's confirmed labels with an explicit human decision.

        Text is the training example, stored locally. The caller must use a new
        document ID when content changes. Scores are 1 for human assignments;
        labels come from the staged vocabulary, never model-produced fields.
        """
        if not document_id or not reviewer.strip() or not assignments:
            raise ValueError("Document ID, reviewer and assignments are required")
        with self._transaction(write=True) as state:
            clean = []
            seen = set()
            for assignment in assignments:
                iri = assignment.get("iri")
                if iri != UNCATEGORIZED_IRI and iri not in state["vocabulary"]:
                    raise ValueError(
                        "Confirmed class is outside the reviewed vocabulary"
                    )
                if iri not in seen:
                    clean.append(
                        {
                            "iri": iri,
                            "label": state["vocabulary"].get(iri, "Uncategorized"),
                            "score": 1.0,
                        }
                    )
                    seen.add(iri)
            revision = self._event(
                state,
                "confirm",
                document_id=document_id,
                assignments=clean,
                text_hash=_digest(text),
                reviewer=reviewer,
            )
            state["confirmed"][document_id] = {
                "text": text,
                "assignments": clean,
                "revision": revision,
                "reviewer": reviewer,
            }
            return revision

    def revoke(self, document_id: str, *, reviewer: str, reason: str = "") -> int:
        """Revoke a confirmation; it is excluded from the next prior fit."""
        if not reviewer.strip():
            raise ValueError("A reviewer is required")
        with self._transaction(write=True) as state:
            if document_id not in state["confirmed"]:
                raise KeyError(document_id)
            del state["confirmed"][document_id]
            return self._event(
                state,
                "revoke",
                document_id=document_id,
                reviewer=reviewer,
                reason=reason,
            )

    def record_inference(
        self,
        document_id: str,
        assignments: list[dict[str, Any]],
        unmatched_names: list[str],
        *,
        snapshot_id: str | None,
    ) -> dict[str, Any] | None:
        """Save suggestions separately and return any current human override."""
        with self._transaction(write=True) as state:
            revision = self._event(
                state, "infer", document_id=document_id, snapshot_id=snapshot_id
            )
            state["inferred"][document_id] = {
                "assignments": copy.deepcopy(assignments),
                "unmatched_names": list(unmatched_names),
                "snapshot_id": snapshot_id,
                "revision": revision,
            }
            for name in unmatched_names:
                name = name.strip()
                if not name:
                    continue
                key = _digest(name.casefold())
                proposal = state["proposals"].setdefault(
                    key,
                    {"name": name, "status": "pending", "document_ids": []},
                )
                if document_id not in proposal["document_ids"]:
                    proposal["document_ids"].append(document_id)
            return copy.deepcopy(state["confirmed"].get(document_id))

    def review_proposal(
        self, proposal_id: str, *, reviewer: str, iri: str | None = None
    ) -> int:
        """Accept a proposal into staged vocabulary, or reject with ``iri=None``.

        Accepting a class name never confirms any document's classification.
        Publish a snapshot and update the caller's class index to use it.
        """
        if not reviewer.strip() or (iri is not None and not iri.strip()):
            raise ValueError(
                "Reviewer and a valid IRI (or None to reject) are required"
            )
        with self._transaction(write=True) as state:
            proposal = state["proposals"][proposal_id]
            if proposal["status"] != "pending":
                raise ValueError("Proposal has already been reviewed")
            proposal.update(
                status="accepted" if iri else "rejected", iri=iri, reviewer=reviewer
            )
            if iri:
                # Mapping an alias to an existing class must not rename it.
                state["vocabulary"].setdefault(iri, proposal["name"])
            return self._event(
                state, "review_proposal", proposal_id=proposal_id, **proposal
            )

    def publish_snapshot(self, *, reviewer: str) -> str:
        """Fit and activate an immutable vocabulary/prior pair atomically."""
        if not reviewer.strip():
            raise ValueError("A reviewer is required")
        with self._transaction(write=True) as state:
            if not state["vocabulary"]:
                raise ValueError("Stage a reviewed vocabulary before publishing")
            examples = []
            sources = {}
            for document_id, confirmed in sorted(state["confirmed"].items()):
                assignments = [
                    {"iri": a["iri"], "label": state["vocabulary"][a["iri"]]}
                    for a in confirmed["assignments"]
                    if a["iri"] in state["vocabulary"] and a["iri"] != UNCATEGORIZED_IRI
                ]
                if assignments:
                    examples.append((confirmed["text"], assignments))
                    sources[document_id] = confirmed["revision"]
            fingerprint = _digest([state["vocabulary"], sources, examples])
            prior = NaiveBayesClassPrior().fit(examples, fingerprint=fingerprint)
            revision = self._event(state, "publish_snapshot", reviewer=reviewer)
            snapshot_id = f"snapshot-{revision}"
            state["snapshots"][snapshot_id] = {
                "vocabulary": dict(state["vocabulary"]),
                "prior": prior.to_dict(),
                "confirmed_revisions": sources,
                "revision": revision,
            }
            state["active_snapshot"] = snapshot_id
            return snapshot_id

    def activate_snapshot(self, snapshot_id: str, *, reviewer: str) -> int:
        """Roll back the prior and staged/active vocabulary as one exact pair."""
        if not reviewer.strip():
            raise ValueError("A reviewer is required")
        with self._transaction(write=True) as state:
            snapshot = state["snapshots"][snapshot_id]
            state["active_snapshot"] = snapshot_id
            state["vocabulary"] = dict(snapshot["vocabulary"])
            return self._event(
                state, "activate_snapshot", snapshot_id=snapshot_id, reviewer=reviewer
            )

    def classification_context(self, document_id: str) -> dict[str, Any]:
        """Read an override and active snapshot consistently in one transaction."""
        with self._transaction() as state:
            snapshot_id = state["active_snapshot"]
            return copy.deepcopy(
                {
                    "confirmed": state["confirmed"].get(document_id),
                    "snapshot_id": snapshot_id,
                    "snapshot": state["snapshots"].get(snapshot_id),
                }
            )
