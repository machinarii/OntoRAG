# Durable configuration and embedding baselines

OntoRAG adopts the startup safeguards introduced in LightRAG v1.5.8: a durable
configuration identity, a working-directory anchor, and per-workspace embedding
baselines. These detect an unexpected backend change or an incompatible embedding
configuration before ordinary storage initialization can accept it.

This is an OntoRAG implementation and schema. It is not a reader or migration
utility for upstream LightRAG configuration databases.

## What is persisted

`ONTORAG_CONFIG_STORAGE` explicitly selects one of `JsonKVStorage`, `PGKVStorage`,
`MongoKVStorage`, or `OpenSearchKVStorage`. Otherwise configuration follows the KV
backend, except Redis falls back to JSON because configuration needs durable
storage. Keep `WORKING_DIR` persistent even when the metadata container is remote.

The configuration container is independent of buffered business-data storage and
workspace override settings. JSON uses `WORKING_DIR/configuration.json`;
PostgreSQL uses `ONTORAG_CONFIGURATION`; MongoDB and OpenSearch use
`ontorag_configuration`. It contains a `$identity` UUID and records describing
embedding model, dimension, and input policy for each workspace's entity,
relationship, and chunk vectors. It contains no model credentials or passwords.

`WORKING_DIR/config_storage_anchor.json` records schema version, backend, and
container UUID. The anchor binds this working directory to that container. A
missing or changed identity under an existing anchor is a refusal, not a fresh
installation. Do not delete the anchor or metadata to bypass a startup error.

## Moving configuration to another backend

`ontorag-migrate-config` moves configuration metadata only. It does not move
business KV data, document status, graph data, vectors, or embedding caches, and
it does not rebuild vectors or reset embedding baselines.

1. Stop every server, worker, and maintenance tool that can write either source
   or target container, including deployments using another working directory.
2. Back up the working directory, its anchor, and the complete source and target
   metadata containers. Keep these backups together with the relevant deployment
   configuration references.
3. Provision the target backend through the normal approved deployment process.
   The command uses the existing backend ClientManagers. It does not request,
   discover, copy, print, or persist credentials. For the owner's environment,
   credential-bearing consumers belong on approved trusted infrastructure; do not
   launch them inside an agent session.
4. Run the offline command, supplying the working directory and target explicitly:

   ```bash
   ontorag-migrate-config --working-dir /srv/ontorag/rag_storage --target-backend PGKVStorage
   ```

   The module form is also available:

   ```bash
   python -m ontorag.tools.migrate_config --working-dir /srv/ontorag/rag_storage --target-backend JsonKVStorage
   ```

5. After success, set the deployment's `ONTORAG_CONFIG_STORAGE` to the selected
   target and restart. If the old selection remains, the anchor mismatch refuses
   startup. Verify the deployment before retiring any old infrastructure.

The source is taken from the anchor rather than a separate source argument. The
command acquires an exclusive working-directory lease, checks that the source
identity exactly matches the anchor, exports every source row, then examines the
target. An unrelated target is refused. A partial copy can resume only if its
identity and every existing row exactly match the source; no foreign rows or
changed values are overwritten.

The command copies the identity first, copies missing rows, verifies the entire
target against the export, and rechecks the source and original anchor. Only then
does it atomically replace the anchor with the target backend. Source rows are
never deleted. Initialization, copy, verification, or cancellation failures before
the anchor switch retain the source selection and finalize backend clients.

After an interruption, inspect the anchor to determine which backend is selected
before retrying. The switch is atomic, but an interruption immediately after it may
prevent the success message from appearing. If the anchor already names the
requested target, the command refuses another same-backend migration. Retained
source data supports recovery; it is not an automatically synchronized backup.

## Embedding compatibility

Baselines distinguish entity, relationship, and chunk vector inputs. Named models
must declare a positive dimension. Chunk baselines also distinguish `plain-v1`
from `contextual-v1`, preserving OntoRAG's contextual retrieval behavior. A model
change, dimension change, or input-policy change cannot be treated as compatible
merely because vectors still exist in an index.

A legacy workspace without baselines needs positive adoption evidence: genuinely
empty source/index pairs or successful compatibility probes of existing vectors.
Missing data, unavailable providers, or inconclusive probes must not be recorded
as a successful match. If a baseline records a model, reopening without a
`model_name` is refused. Restoring the previous model/input policy or completing a
verified offline rebuild is the recovery path; moving the configuration container
does not resolve an embedding mismatch.

## Limits and recovery

The lease coordinates processes using the same working directory and a filesystem
that supports the required locks. It cannot stop another deployment, database
administrator, or external writer from changing the same remote container through
another working directory. All such writers must be stopped for migration.

The export is deliberately complete and held in memory; this container is for
small configuration metadata, not documents. Backend errors, malformed records,
and incomplete exports fail closed. Automatic credential changes, automatic target
clearing, automatic backend fallback after an anchored failure, and automatic
baseline replacement are outside this tool's scope.

If migration refuses an unrelated populated target, choose an empty target through
your normal database administration process or restore a known matching copy.
If startup refuses a replaced or missing container, restore the original container
and matching anchor from backup. Review the actual selected backend before any
manual recovery operation; never delete identity records to force startup.
