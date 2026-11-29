# Upgrading OntoRAG after the LightRAG 1.5.8 ports

This update adopts breaking changes where they protect stored data, access, and
caller correctness. It does not replace OntoRAG with upstream LightRAG. Existing
YAGO, visual retrieval, contextual embeddings, parser adapters, and purge recovery
contracts remain. The package version is not a claim of upstream release parity.

## What improves

- **Stored-vector integrity:** a durable configuration container records the
  declared embedding model, dimension, and chunk input policy. A mismatch refuses
  startup before vector initialization. A deployment anchor detects accidental
  configuration-backend changes or replacement of the configuration database.
- **Access control:** `/api/*` is no longer publicly whitelisted by default.
  Protected WebUI sessions use account authentication; browser API keys are removed.
- **Reliable errors:** query failures raise instead of masquerading as empty
  results. Reasoning-only non-streaming output is rejected before cache writes.
- **Supported runtime and valid ingress:** Python 3.11+ and a 64-token minimum for
  new chunk configurations; older saved smaller configurations still resume.

## Rollout

1. Back up the business stores and working directory. Stop every server and
   maintenance tool that writes these stores. Deploy backend and WebUI together.
   This release changes interfaces; do not perform a mixed-version rolling update.
2. Use Python 3.11 or newer and install from the updated lockfile. The supported
   runtime used for local verification was Python 3.13.
3. Keep `WORKING_DIR` persistent even when business data is remote. It now holds
   `config_storage_anchor.json`; JSON configuration additionally uses
   `configuration.json`. Back up both with the business stores.
4. `ONTORAG_CONFIG_STORAGE` defaults to the business KV backend, except Redis
   falls back to JSON with a warning. Supported choices: `JsonKVStorage`,
   `PGKVStorage`, `MongoKVStorage`, `OpenSearchKVStorage`. This is a dedicated
   configuration container, unaffected by business workspace-override variables.
5. Declare the actual embedding `model_name` and dimension. On first adoption of
   existing vectors the embedding service must be reachable to reproduce sampled
   vectors. A missing/inconclusive probe leaves that target's baseline unrecorded
   and logs a warning; it never stamps a model inferred from dimension alone.
6. Review explicitly configured `WHITELIST_PATHS`; an existing `/api/*` entry still
   makes Ollama routes public. Configure protected Ollama clients to authenticate.
   For protected WebUI deployments, configure accounts through the normal private
   provisioning process, then sign in. API-key-only deployments remain available
   to programmatic clients but display WebUI configuration guidance.
7. Update library callers to catch query exceptions. Streaming clients must handle
   errors after an initial successful response. New chunks smaller than 64 tokens
   now fail validation; workspace names beginning with `$` must use the previously
   sanitized name explicitly instead of relying on implicit renaming.

No live store, account, credential, or running deployment was migrated while
implementing this code. Secrets remain outside configuration metadata.

## Recovery and maintenance

[ConfigurationMigration158.md](ConfigurationMigration158.md) describes
`ontorag-migrate-config`. It copies metadata, verifies it, switches the anchor
last, and keeps the source intact. It does not migrate business data.

For an intentional embedding model or contextual-input change, stop all writers
and run `ontorag-rebuild-vdb` using the desired embedding configuration. Rebuild
all affected targets. The tool takes the exclusive deployment lease, reads graph
sources through strict bounded exports before dropping vector targets, and only
records new baselines after complete, flushed rebuilds. A partial rebuild keeps
old baseline records so restart cannot treat it as a completed model migration.
Changing only the chunk input policy requires rebuilding chunks; changing the
embedding model requires rebuilding entities, relationships and chunks.

A successful destructive document clear does not discard the model guard. To
change models after clearing, the offline rebuild can rebuild empty targets and
record their new baselines. Do not delete the anchor to bypass a mismatch.
Old model-specific vector containers are not automatically removed by this port;
retire them through normal database administration after verifying the new index.

## Limits

- The metadata schema/container names belong to OntoRAG and are not interchangeable
  with upstream LightRAG configuration files.
- Runtime and migration leases coordinate one shared working directory. Different
  directories/machines using the same remote stores require operator coordination;
  simultaneous writers to one workspace remain unsupported. Gunicorn takes its
  JSON workspace claim before fork so its own workers share a single server claim.
- Without a declared `model_name`, a new workspace cannot record a model baseline;
  coverage checks still run. A recorded workspace refuses an unnamed replacement.
- Baselines detect declared model/input-policy changes. Per-container provenance
  markers and detection of arbitrary external vector-data replacement are separate
  upstream work. Visual retrieval retains its independent model/dimension checks.
- Some legacy adoption probes may be inconclusive; that condition is reported and
  retried, not silently certified. Rebuild is the deterministic recovery path.
- Remote database checks use mocked services, not live migration tests. Windows
  locking has not been exercised locally. On platforms where locking is unavailable
  this port refuses the lease rather than pretending migration is exclusive.

## Validation

Verified locally on 2026-11-28:

- Full non-integration backend suite on Python 3.13: **8,299 passed, 47 skipped,
  154 integration tests deselected**. Tests ran with `PYTHON_DOTENV_DISABLED=1`;
  external services were mocked. Skips include unavailable optional dependencies
  and spaCy models.
- Final API configuration subset, including three additional reserved-workspace
  regression cases: **146 passed**.
- Follow-up keyword compatibility ports: extraction, LLM, API configuration/routes,
  configuration lifecycle, positional compatibility and core query-error tests:
  **1,782 passed, 4 integration tests deselected**. This subset was run after the
  full-suite result above; no frontend code changed in the follow-up.
- WebUI: **634 passed**, TypeScript checking passed, ESLint passed with one
  existing unused-disable warning, and the production build passed.
- Changed Python files passed the CI-pinned Ruff 0.15.17 checks and formatting;
  `git diff --check` passed.

See also [authentication](AuthMigration158.md), [query errors](QueryMigration158.md),
[runtime and chunking](RuntimeMigration158.md), and the
[graph-engineering roadmap](UpstreamLightRAGReview.md).
