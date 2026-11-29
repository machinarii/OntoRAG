# LightRAG breaking-change adoption implementation plan

**Goal:** Adopt the storage-integrity, authentication, runtime, and error-handling benefits of LightRAG 1.5.8 without discarding OntoRAG features.

**Architecture:** Port behavior at the fork's existing boundaries. Configuration metadata must be durable and independently readable before business storage starts; graph recovery stays governed by existing journals and anchors. Independent authentication and query/runtime work runs in parallel, with storage integration and final verification coordinated here.

**Tech stack:** Python 3.11+, async storage adapters, FastAPI, React/Bun.

**Spec:** User-authorized breaking migration; upstream v1.5.8 at `7169588d0a27f86d30e5de48c60301a899e61b93`; initial gap review in `docs/UpstreamLightRAGReview.md`.

## Constraints and review focus

- No live data migration, credential changes, or agent-setting edits.
- Preserve empty query results; propagate execution failures and reject reasoning-only answers before caching.
- Fail closed on configuration corruption, identity replacement, and model mismatch; never infer old embedding identity from dimensionality alone.
- Failed startup must release resources and remain unusable until replaced by a new instance.
- Preserve legacy persisted chunk settings while rejecting new undersized chunks.
- Remove old browser API-key state without reading/disclosing any real values.

## Tasks

- [x] Storage: add configuration backends, deployment identity and workspace embedding baselines; wire startup/finalize, clear and rebuild; provide offline migration guidance and tests for new/legacy/mismatched/corrupt stores.
- [x] Authentication: secure Ollama defaults and account-only WebUI, migrate old client storage, run backend auth tests and all frontend checks.
- [x] Query errors: port failure propagation and reasoning-only rejection; run library/REST/cache regression tests.
- [x] Runtime: raise Python floor and validate 64-token ingress minimum while retaining resumability; run config/parser/pipeline checks.
- [x] Integration: inspect combined changes, run full backend suite because storage initialization is cross-cutting, run formatting and document migration requirements and measured limitations.
