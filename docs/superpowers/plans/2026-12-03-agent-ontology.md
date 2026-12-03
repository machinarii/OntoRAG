# Agent Ontology Implementation Plan

**Goal:** Agents extend missing ontology concepts and relationships through explicit review.
**Architecture:** Workspace-local SQLite proposals and immutable snapshots; pure snapshot adapters integrate with existing validation and taxonomy APIs.
**Tech Stack:** Python 3.11+, sqlite3, dataclasses; existing pytest/asyncio.
**Spec:** ../specs/2026-12-03-agent-ontology.md

## Global constraints

No NVIDIA runtime dependency, model calls, credentials, human UI or YAGO edits.
Pending proposals never affect extraction. Review requires a separate agent ID,
source quotation verification, and a matching base revision.

## Review focus

- A rejected or stale proposal cannot alter an active snapshot.
- Concurrent accept operations cannot lose an accepted change.
- Failed evidence reads or cancelled review cannot publish a snapshot.
- Alias normalization cannot merge unrelated concepts silently.
- Ontology schema relationships cannot be mistaken for source-backed KG facts.

## Tasks

- [x] Implement typed definitions and deterministic hierarchy/alias validation in
  `ontorag/custom_ontology.py`; test in `tests/test_custom_ontology.py`.
- [x] Implement transactional propose/review/snapshot/rollback with evidence storage
  reads and revisions; test failure and concurrency boundaries.
- [x] Implement snapshot extraction policy, prompt guidance, document-class export
  and agent term coverage; test through `validate_extraction`.
- [x] Document agent usage and NVIDIA findings with exact upstream source links.
- [x] Run custom ontology, extraction and existing taxonomy feedback tests; review
  diff and report outcomes before resuming LightRAG work.
