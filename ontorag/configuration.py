"""Configuration identity and per-workspace embedding baselines.

Implements the startup ordering introduced by LightRAG 1.5.8, adapted to
OntoRAG's contextual vectors. The metadata schema is OntoRAG-owned, not a
LightRAG database interchange format. No credential values are stored here.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from pathlib import Path

from ontorag.configuration_storage import (
    ConfigurationError,
    ConfigurationStorage,
    read_json,
    write_json,
)
from ontorag.utils import logger, validate_workspace

# A process may open several SDK instances, but a second server must not
# claim the same JSON workspace. Only designated Gunicorn pre-fork claims
# may be adopted by freshly created worker leases.
_LEASES = {}


class FileLease:
    def __init__(self, path, *, shared=False, reuse=True, inherit=False):
        self.path = Path(path)
        self.shared = shared
        self.reuse = reuse
        self.inherit = inherit
        self.key = None
        self.stream = None

    def acquire(self):
        if self.key is not None or self.stream is not None:
            return
        key = (os.getpid(), str(self.path.resolve()), self.shared)
        if self.reuse and key not in _LEASES:
            for old_key, entry in list(_LEASES.items()):
                if (
                    old_key[0] != key[0]
                    and old_key[1:] == key[1:]
                    and len(entry) > 2
                    and entry[2]
                ):
                    # Only explicit Gunicorn pre-fork claims are inheritable.
                    _LEASES[key] = [entry[0], 0, True]
                    del _LEASES[old_key]
                    break
        if self.reuse and key in _LEASES:
            _LEASES[key][1] += 1
            self.key = key
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                if not stream.read(1):
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(
                    stream,
                    (fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX) | fcntl.LOCK_NB,
                )
        except OSError as exc:
            stream.close()
            raise ConfigurationError(
                f"Configuration is in use or cannot be locked: {self.path}. Stop other servers/tools before migration."
            ) from exc
        self.stream = stream
        if self.reuse:
            _LEASES[key] = [stream, 1, self.inherit]
            self.key = key

    def close(self):
        stream = self.stream
        self.stream = None
        if self.key is not None:
            key, self.key = self.key, None
            entry = _LEASES.get(key)
            if entry is None:
                return
            entry[1] -= 1
            if entry[1]:
                return
            stream = entry[0]
            del _LEASES[key]
        self.stream = None
        if stream is not None:
            stream.close()


def select_backend(selected, kv_storage):
    if selected:
        return selected
    if kv_storage == "RedisKVStorage":
        logger.warning(
            "Redis cannot hold durable configuration; using JsonKVStorage. Keep WORKING_DIR persistent."
        )
        return "JsonKVStorage"
    return kv_storage


class ConfigurationManager:
    def __init__(self, working_dir, workspace, backend, *, maintenance=False):
        validate_workspace(workspace)
        if workspace.startswith("$"):
            raise ValueError(
                "Workspace names starting with $ are reserved for configuration"
            )
        self.working_dir = str(Path(working_dir).resolve())
        self.workspace = workspace
        self.backend = backend
        self.store = ConfigurationStorage(backend, self.working_dir)
        self.anchor = Path(self.working_dir) / "config_storage_anchor.json"
        self.lease = FileLease(
            Path(self.working_dir) / ".ontorag_configuration.lock",
            shared=not maintenance,
            reuse=not maintenance,
        )
        self.workspace_lease = FileLease(
            Path(self.working_dir) / workspace / ".ontorag_configuration_workspace.lock"
        )
        self.opened = False

    def key(self, target):
        return f"workspace:{json.dumps(self.workspace)}:embedding:{target}"

    async def open(self):
        self.lease.acquire()
        try:
            if self.backend == "JsonKVStorage":
                self.workspace_lease.acquire()
            anchor = read_json(self.anchor)
            if self.anchor.exists() and not anchor:
                raise ConfigurationError(
                    "Empty configuration anchor; restore it from backup"
                )
            if anchor and (
                type(anchor.get("schema")) is not int
                or anchor.get("schema") != 1
                or anchor.get("backend") != self.backend
            ):
                raise ConfigurationError(
                    "Configuration backend differs from the deployment anchor; use ontorag-migrate-config offline"
                )
            await self.store.initialize()
            # A process-tree external lock serializes first binding across
            # servers using this working directory and different workspaces.
            bind = FileLease(
                Path(self.working_dir) / ".ontorag_configuration_bind.lock", reuse=False
            )
            for attempt in range(100):
                try:
                    bind.acquire()
                    break
                except ConfigurationError:
                    if attempt == 99:
                        raise
                    await asyncio.sleep(0.05)
            try:
                anchor = read_json(self.anchor)
                identity = await self.store.get("$identity")
                if identity is not None:
                    try:
                        identity_uuid = str(uuid.UUID(identity["uuid"]))
                    except (ValueError, KeyError, TypeError, AttributeError) as exc:
                        raise ConfigurationError(
                            "Malformed configuration container identity"
                        ) from exc
                    if identity != {"uuid": identity_uuid}:
                        raise ConfigurationError(
                            "Malformed configuration container identity"
                        )
                if anchor:
                    if anchor != {
                        "schema": 1,
                        "backend": self.backend,
                        "uuid": (identity or {}).get("uuid"),
                    }:
                        raise ConfigurationError(
                            "Configuration container was changed, lost its identity, or was replaced. Restore the original container/anchor."
                        )
                else:
                    if identity is None:
                        identity = {"uuid": str(uuid.uuid4())}
                        identity = await self.store.put_if_absent("$identity", identity)
                        if (
                            set(identity) != {"uuid"}
                            or str(uuid.UUID(identity["uuid"])) != identity["uuid"]
                        ):
                            raise ConfigurationError(
                                "Malformed concurrent configuration identity"
                            )
                    else:
                        logger.warning(
                            "Configuration anchor absent; binding to the existing container. Include WORKING_DIR in backups."
                        )
                    write_json(
                        self.anchor, {"schema": 1, "backend": self.backend, **identity}
                    )
            finally:
                bind.close()
            self.opened = True
        except BaseException:
            await self.close()
            raise

    async def close(self):
        try:
            await self.store.finalize()
        finally:
            self.workspace_lease.close()
            self.lease.close()
            self.opened = False

    @staticmethod
    def expected(embedding, target, contextual=False):
        model = getattr(embedding, "model_name", None)
        if not isinstance(model, str) or not model.strip():
            return None
        dim = getattr(embedding, "embedding_dim", None)
        if not isinstance(dim, int) or isinstance(dim, bool) or dim <= 0:
            raise ConfigurationError(
                "Named embedding model must declare a positive embedding_dim"
            )
        return {
            "schema": 1,
            "model": model.strip(),
            "dimension": dim,
            "input_policy": "contextual-v1"
            if target == "chunks" and contextual
            else "plain-v1",
        }

    async def precheck(self, embedding, contextual=False):
        missing = []
        for target in ("entities", "relationships", "chunks"):
            expected = self.expected(embedding, target, contextual)
            recorded = await self.store.get(self.key(target))
            if recorded is None:
                missing.append(target)
            elif expected is None:
                raise ConfigurationError(
                    "This workspace records an embedding model; declare model_name before reopening it"
                )
            elif json.dumps(recorded, sort_keys=True) != json.dumps(
                expected, sort_keys=True
            ):
                raise ConfigurationError(
                    f"Embedding baseline mismatch for {target}; restore the previous embedding model/input policy or rebuild vectors offline"
                )
        return missing

    async def establish(self, rag, missing):
        from ontorag.vector_space_gate import check_vector_space_at_startup

        if not getattr(rag.entities_vdb, "persists_vectors", True):
            return
        named_model = (
            self.expected(
                rag.embedding_func, "chunks", rag.enable_contextual_embeddings
            )
            is not None
        )
        if not named_model:
            logger.warning(
                "Embedding model_name is absent; embedding baselines cannot be recorded for this workspace"
            )
        evidence = await check_vector_space_at_startup(
            graph=rag.chunk_entity_relation_graph,
            entities_vdb=rag.entities_vdb,
            relationships_vdb=rag.relationships_vdb,
            chunks_vdb=rag.chunks_vdb,
            text_chunks=rag.text_chunks,
            doc_status=rag.doc_status,
            embedding_func=rag.embedding_func,
            baseline_targets=missing if named_model else [],
        )
        if not named_model:
            return
        for target in missing:
            empty = (
                evidence.source_populated.get(target) is False
                and evidence.index_empty.get(target) is True
            )
            matched = evidence.probes.get(target) is True
            if not empty and not matched:
                logger.warning(
                    f"Embedding baseline for {target} remains unrecorded: no positive adoption evidence. Retry with the embedding service available or rebuild offline."
                )
                continue
            if target == "chunks" and matched:
                if not await self._check_chunk_policy(rag):
                    logger.warning(
                        "Chunk baseline remains unrecorded: no complete readable input-policy sample"
                    )
                    continue
            expected = self.expected(
                rag.embedding_func, target, rag.enable_contextual_embeddings
            )
            recorded = await self.store.put_if_absent(self.key(target), expected)
            if json.dumps(recorded, sort_keys=True) != json.dumps(
                expected, sort_keys=True
            ):
                raise ConfigurationError(
                    f"Concurrent embedding baseline mismatch for {target}"
                )

    async def _check_chunk_policy(self, rag):
        from ontorag.vector_space_gate import _sample_chunk_ids
        from ontorag.retrieval.index import search_text

        ids = await _sample_chunk_ids(rag.text_chunks, 32)
        vectors = await rag.chunks_vdb.get_by_ids(ids)
        sources = await rag.text_chunks.get_by_ids(ids)
        if not ids or len(sources) != len(ids):
            return False
        for key, source in zip(ids, sources):
            if source is None:
                return False
            row = next((row for row in vectors if row and row.get("id") == key), None)
            if row is None:
                return False
            expected = source["content"]
            if rag.enable_contextual_embeddings:
                enriched = search_text(source)
                limit = getattr(rag.embedding_func, "max_token_size", None)
                if not limit or len(rag.tokenizer.encode(enriched)) <= limit:
                    expected = enriched
            if row.get("content") != expected:
                raise ConfigurationError(
                    "Legacy chunk input policy differs; rebuild chunk vectors before adopting this configuration"
                )
        return True

    async def record_rebuilt(
        self,
        embedding,
        contextual=False,
        targets=("entities", "relationships", "chunks"),
    ):
        """Called only after a verified complete rebuild/clear, never on startup refusal."""
        for target in targets:
            value = self.expected(embedding, target, contextual)
            if value is None:
                raise ConfigurationError(
                    "Rebuilding a baseline requires model_name and embedding_dim"
                )
            await self.store.put(self.key(target), value)
