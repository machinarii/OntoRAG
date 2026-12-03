"""Agent-reviewed domain ontology overlays; no model calls or automatic adoption.

The SQLite registry is a local, workspace-scoped control plane, not a KG store.
Agents are audit labels supplied by the trusted host, not authenticated identities.
"""

from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal


class OntologyConflictError(ValueError):
    """Ontology revision or reviewed source context changed before publication."""


def _text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a nonempty string")
    return value.strip()


def _name(value: str) -> str:
    # Match extraction's space-stripped entity types, and canonical Unicode.
    return "".join(unicodedata.normalize("NFC", value).casefold().split())


def _digest(value) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


@dataclass(frozen=True)
class OntologyClass:
    iri: str
    label: str
    description: str
    scope: Literal["entity", "document"] = "entity"
    parents: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()

    def __post_init__(self):
        for key in ("iri", "label", "description"):
            object.__setattr__(self, key, _text(getattr(self, key), key))
        if any(c.isspace() for c in self.iri):
            raise ValueError("Ontology IDs cannot contain whitespace")
        if self.scope not in ("entity", "document"):
            raise ValueError("scope must be entity or document")
        for key in ("parents", "aliases"):
            values = getattr(self, key)
            if not isinstance(values, (tuple, list)):
                raise ValueError(f"{key} must be a sequence")
            object.__setattr__(self, key, tuple(_text(v, key) for v in values))


@dataclass(frozen=True)
class OntologyRelation:
    iri: str
    label: str
    description: str
    domain: str
    range: str
    aliases: tuple[str, ...] = ()
    symmetric: bool = False

    def __post_init__(self):
        for key in ("iri", "label", "description", "domain", "range"):
            object.__setattr__(self, key, _text(getattr(self, key), key))
        if any(c.isspace() for c in self.iri):
            raise ValueError("Ontology IDs cannot contain whitespace")
        if type(self.symmetric) is not bool:
            raise ValueError("symmetric must be a boolean")
        if not isinstance(self.aliases, (tuple, list)):
            raise ValueError("aliases must be a sequence")
        object.__setattr__(
            self, "aliases", tuple(_text(v, "alias") for v in self.aliases)
        )


@dataclass(frozen=True)
class OntologyEvidence:
    chunk_id: str
    quote: str

    def __post_init__(self):
        for key in ("chunk_id", "quote"):
            object.__setattr__(self, key, _text(getattr(self, key), key))


def _validate(classes, relations):
    """Validate a DAG and unambiguous names; compute ancestor sets iteratively."""
    names = {"entity": {}, "document": {}, "relation": {}}
    for scope, records in (("class", classes), ("relation", relations)):
        for iri, record in records.items():
            if record.iri != iri:
                raise ValueError("Record ID mismatch")
            bucket = names[record.scope if scope == "class" else "relation"]
            for label in (iri, record.label, *record.aliases):
                key = _name(label)
                if not key or (key in bucket and bucket[key] != iri):
                    raise ValueError(f"Ambiguous ontology name: {label}")
                if "," in label:
                    raise ValueError("Ontology names cannot contain keyword delimiters")
                bucket[key] = iri
    ancestors = {}
    pending = set(classes)
    for iri, item in classes.items():
        for parent in item.parents:
            if parent not in classes:
                raise ValueError(f"Unknown parent: {parent}")
            if classes[parent].scope != item.scope:
                raise ValueError("Parent and child must have the same scope")
    while pending:
        ready = sorted(
            iri for iri in pending if all(p in ancestors for p in classes[iri].parents)
        )
        if not ready:
            raise ValueError("Ontology hierarchy contains a cycle")
        for iri in ready:
            ancestors[iri] = {iri}.union(*(ancestors[p] for p in classes[iri].parents))
            pending.remove(iri)
    for relation in relations.values():
        for iri in (relation.domain, relation.range):
            if iri not in classes or classes[iri].scope != "entity":
                raise ValueError(
                    "Relation domain/range must name existing entity classes"
                )
    return names, ancestors


class OntologySnapshot:
    """Detached, pinned ontology with pure adapters; never reads the live registry."""

    def __init__(self, snapshot_id: str, payload: dict):
        self.snapshot_id = snapshot_id
        self._payload = copy.deepcopy(payload)
        self._classes = {c["iri"]: OntologyClass(**c) for c in payload["classes"]}
        self._relations = {
            r["iri"]: OntologyRelation(**r) for r in payload["relations"]
        }
        self._names, self._ancestors = _validate(self._classes, self._relations)

    def export(self) -> dict:
        return copy.deepcopy(self._payload)

    def term_coverage(self, terms: list[str], *, scope: str = "entity") -> dict:
        """Vocabulary coverage only, NOT evidence sufficiency or answerability."""
        if scope not in self._names:
            raise ValueError("Unknown ontology scope")
        mapped, missing = {}, []
        for term in dict.fromkeys(terms):
            _text(term, "term")
            iri = self._names[scope].get(_name(term))
            if iri is None:
                missing.append(term)
            else:
                mapped[term] = iri
        return {"snapshot_id": self.snapshot_id, "mapped": mapped, "unmapped": missing}

    def document_classes(self):
        """Export classes for a SEPARATE taxonomy store and existing class index."""
        from ontorag.taxonomy.parser import YagoClass

        return [
            YagoClass(c.iri, c.label, c.description, list(c.parents))
            for c in self._classes.values()
            if c.scope == "document"
        ]

    def extraction_guidance(self) -> str:
        rows = ["Use the following reviewed ontology as type and relation guidance."]
        for c in self._classes.values():
            if c.scope == "entity":
                rows.append(
                    f"Type {c.label}: {c.description}. "
                    f"Aliases: {', '.join(c.aliases) or 'none'}. "
                    f"Parents: {', '.join(self._classes[p].label for p in c.parents) or 'none'}."
                )
        for r in self._relations.values():
            rows.append(
                f"Relation {r.label}: {self._classes[r.domain].label} -> "
                f"{self._classes[r.range].label}. {r.description}"
            )
        return "\n".join(rows)

    def extraction_policy(self):
        """Subset-only filter for OntoRAG's fresh extraction AND cache replay seam."""

        if not self._names["entity"]:
            raise ValueError("Extraction requires at least one reviewed entity class")

        def policy(chunk_id, text, nodes, edges):
            kept = {
                name: [
                    r
                    for r in records
                    if _name(r.get("entity_type", "")) in self._names["entity"]
                ]
                for name, records in nodes.items()
            }
            kept = {k: v for k, v in kept.items() if v}
            accepted = {}
            for pair, records in edges.items():
                if not all(endpoint in kept for endpoint in pair):
                    continue
                src = {
                    self._names["entity"][_name(r["entity_type"])]
                    for r in kept[pair[0]]
                }
                tgt = {
                    self._names["entity"][_name(r["entity_type"])]
                    for r in kept[pair[1]]
                }
                valid = []
                for record in records:
                    for keyword in record.get("keywords", "").split(","):
                        iri = self._names["relation"].get(_name(keyword))
                        if iri is None:
                            continue
                        rule = self._relations[iri]
                        if any(
                            (
                                rule.domain in self._ancestors[s]
                                and rule.range in self._ancestors[t]
                            )
                            or (
                                rule.symmetric
                                and rule.range in self._ancestors[s]
                                and rule.domain in self._ancestors[t]
                            )
                            for s in src
                            for t in tgt
                        ):
                            valid.append(record)
                            break
                if valid:
                    accepted[pair] = valid
            return kept, accepted

        return policy


class OntologyRegistry:
    """Local SQLite registry. The host authorizes access to each workspace.

    ``base_classes`` optionally seeds immutable existing classes on FIRST use
    (e.g. a chosen YAGO vocabulary). Importing the base is trusted provisioning,
    not model discovery. Later additions must use the urn:ontorag: namespace.
    """

    def __init__(self, path: str | Path, *, workspace: str, base_classes=()):
        self.path = Path(path)
        self.workspace = _text(workspace, "workspace")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        classes = self._unique(base_classes)
        _validate(classes, {})
        payload = self._payload(classes, {})
        snapshot_id = _digest(payload)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS ontology_state (workspace TEXT PRIMARY KEY, state TEXT NOT NULL)"
            )
            db.execute(
                "INSERT OR IGNORE INTO ontology_state VALUES (?, ?)",
                (
                    self.workspace,
                    _json(
                        {
                            "schema": 1,
                            "revision": 0,
                            "active_snapshot": snapshot_id,
                            "snapshots": {snapshot_id: payload},
                            "proposals": {},
                            "history": [],
                            "base_classes": payload["classes"],
                        }
                    ),
                ),
            )
            saved = json.loads(
                db.execute(
                    "SELECT state FROM ontology_state WHERE workspace=?",
                    (self.workspace,),
                ).fetchone()[0]
            )
            if base_classes and saved["base_classes"] != json.loads(
                _json(payload["classes"])
            ):
                raise ValueError(
                    "Existing base ontology differs; it cannot be replaced"
                )

    @staticmethod
    def _unique(records):
        values = {}
        for record in records:
            if record.iri in values:
                raise ValueError(f"Duplicate ontology ID: {record.iri}")
            values[record.iri] = record
        return values

    @staticmethod
    def _payload(classes, relations):
        return {
            "classes": [asdict(classes[k]) for k in sorted(classes)],
            "relations": [asdict(relations[k]) for k in sorted(relations)],
        }

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            db.execute("BEGIN IMMEDIATE")
            state = json.loads(
                db.execute(
                    "SELECT state FROM ontology_state WHERE workspace=?",
                    (self.workspace,),
                ).fetchone()[0]
            )
            if state["schema"] != 1:
                raise ValueError("Unsupported ontology registry schema")
            yield state
            db.execute(
                "UPDATE ontology_state SET state=? WHERE workspace=?",
                (_json(state), self.workspace),
            )
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def inspect(self) -> dict:
        with self._transaction() as state:
            return copy.deepcopy(state)

    def snapshot(self) -> OntologySnapshot:
        state = self.inspect()
        key = state["active_snapshot"]
        return OntologySnapshot(key, state["snapshots"][key])

    def propose(
        self,
        *,
        agent_id: str,
        classes=(),
        relations=(),
        evidence,
        rationale: str,
        expected_revision: int,
        definition_evidence: dict[str, list[OntologyEvidence]] | None = None,
    ) -> str:
        agent_id = _text(agent_id, "agent_id")
        rationale = _text(rationale, "rationale")
        new_classes, new_relations = self._unique(classes), self._unique(relations)
        if not new_classes and not new_relations:
            raise ValueError("Proposal must add at least one definition")
        citations = [asdict(item) for item in evidence]
        if not citations:
            raise ValueError("Proposal requires cited evidence")
        with self._transaction() as state:
            self._check_revision(state, expected_revision)
            active = state["snapshots"][state["active_snapshot"]]
            combined_classes = {c["iri"]: OntologyClass(**c) for c in active["classes"]}
            combined_relations = {
                r["iri"]: OntologyRelation(**r) for r in active["relations"]
            }
            # A rollback cannot make a previously published identity available
            # for a different meaning. Restore old definitions by activation.
            all_ids = {
                item["iri"]
                for snapshot in state["snapshots"].values()
                for kind in ("classes", "relations")
                for item in snapshot[kind]
            }
            additions = list(new_classes) + list(new_relations)
            if len(set(additions)) != len(additions) or any(
                i in all_ids for i in additions
            ):
                raise ValueError("Ontology IDs cannot be replaced or reused")
            if any(
                not i.startswith("urn:ontorag:") or i == "urn:ontorag:"
                for i in additions
            ):
                raise ValueError("Custom IDs must start with urn:ontorag:")
            combined_classes.update(new_classes)
            combined_relations.update(new_relations)
            _validate(combined_classes, combined_relations)
            proposal = {
                "author": agent_id,
                "rationale": rationale,
                "base_revision": expected_revision,
                "evidence": citations,
                "candidate": self._payload(combined_classes, combined_relations),
            }
            if definition_evidence is not None:
                if set(definition_evidence) != set(additions):
                    raise ValueError("Every added definition must have evidence")
                support = {
                    iri: [asdict(c) for c in refs]
                    for iri, refs in definition_evidence.items()
                }
                if any(
                    not refs or any(c not in citations for c in refs)
                    for refs in support.values()
                ):
                    raise ValueError(
                        "Definition evidence must use the proposal citations"
                    )
                proposal["definition_evidence"] = support
            key = _digest(proposal)
            if key not in state["proposals"]:
                state["proposals"][key] = {**proposal, "status": "pending"}
                state["history"].append(
                    {"kind": "propose", "proposal_id": key, "agent_id": agent_id}
                )
            return key

    @staticmethod
    def _check_revision(state, expected):
        if type(expected) is not int or state["revision"] != expected:
            raise OntologyConflictError(
                "Active ontology changed; inspect and re-propose"
            )

    async def review(
        self,
        proposal_id: str,
        *,
        agent_id: str,
        decision: str,
        rationale: str,
        chunk_storage=None,
        expected_evidence_hashes: dict[str, str] | None = None,
    ) -> str | None:
        """Accept only after the reviewer checks evidence in the SAME workspace.

        Storage must expose workspace and async get_by_ids(ids), returning aligned
        chunk rows with content. Read failures/cancellation leave proposals pending.
        Quotes are checked literally; entailment remains the reviewer's job.
        expected_evidence_hashes optionally pins the full content actually seen
        by the reviewer; a mismatch refuses acceptance even if quotes survive.
        """
        agent_id = _text(agent_id, "agent_id")
        rationale = _text(rationale, "rationale")
        if decision not in ("accept", "reject"):
            raise ValueError("decision must be accept or reject")
        proposal = self.inspect()["proposals"][proposal_id]
        if proposal["status"] != "pending":
            raise ValueError("Proposal has already been reviewed")
        if proposal["author"] == agent_id:
            raise ValueError("Review requires a different agent identity")
        hashes = {}
        if decision == "accept":
            if (
                chunk_storage is None
                or getattr(chunk_storage, "workspace", None) != self.workspace
            ):
                raise ValueError("Review requires chunk storage for this workspace")
            ids = list(dict.fromkeys(c["chunk_id"] for c in proposal["evidence"]))
            rows = await chunk_storage.get_by_ids(ids)
            if not isinstance(rows, list) or len(rows) != len(ids):
                raise ValueError("Evidence lookup is incomplete")
            sources = dict(zip(ids, rows))
            for citation in proposal["evidence"]:
                row = sources[citation["chunk_id"]]
                content = row.get("content") if isinstance(row, dict) else None
                if not isinstance(content, str) or citation["quote"] not in content:
                    raise ValueError("Cited evidence is absent or no longer matches")
                hashes[citation["chunk_id"]] = _digest(content)
        if decision == "accept" and expected_evidence_hashes is not None:
            if hashes != expected_evidence_hashes:
                raise OntologyConflictError(
                    "Evidence changed after agent review; review again"
                )
        with self._transaction() as state:
            current = state["proposals"][proposal_id]
            if current["status"] != "pending":
                raise OntologyConflictError("Proposal was reviewed concurrently")
            snapshot_id = None
            if decision == "accept":
                self._check_revision(state, proposal["base_revision"])
                payload = current["candidate"]
                snapshot_id = _digest(payload)
                state["snapshots"][snapshot_id] = payload
                state["active_snapshot"] = snapshot_id
                state["revision"] += 1
            current.update(
                status="accepted" if decision == "accept" else "rejected",
                reviewer=agent_id,
                review_rationale=rationale,
                evidence_hashes=hashes,
                snapshot_id=snapshot_id,
            )
            state["history"].append(
                {
                    "kind": decision,
                    "proposal_id": proposal_id,
                    "agent_id": agent_id,
                    "revision": state["revision"],
                    "rationale": rationale,
                    "snapshot_id": snapshot_id,
                }
            )
            return snapshot_id

    def activate_snapshot(
        self, snapshot_id: str, *, agent_id: str, rationale: str, expected_revision: int
    ) -> None:
        agent_id = _text(agent_id, "agent_id")
        rationale = _text(rationale, "rationale")
        with self._transaction() as state:
            self._check_revision(state, expected_revision)
            if snapshot_id not in state["snapshots"]:
                raise KeyError(snapshot_id)
            state["active_snapshot"] = snapshot_id
            state["revision"] += 1
            state["history"].append(
                {
                    "kind": "activate",
                    "agent_id": agent_id,
                    "rationale": rationale,
                    "snapshot_id": snapshot_id,
                    "revision": state["revision"],
                }
            )
