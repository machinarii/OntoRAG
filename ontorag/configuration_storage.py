"""Durable configuration containers, separate from buffered business data.

Only non-secret identity and embedding metadata belongs here. Writes are
verified immediately; workspace override variables cannot redirect the container.
"""

from __future__ import annotations

import asyncio
import copy
import errno
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

from ontorag.file_atomic import atomic_write

BACKENDS = ("JsonKVStorage", "PGKVStorage", "MongoKVStorage", "OpenSearchKVStorage")
CONTAINER = "ontorag_configuration"
_MISSING = object()


class ConfigurationError(RuntimeError):
    """A configuration identity cannot be established safely."""


def read_json(path: Path) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ConfigurationError(f"Unreadable configuration file: {path}") from exc
    if not isinstance(value, dict):
        raise ConfigurationError(f"Configuration file is not an object: {path}")
    return value


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    def write(tmp):
        with open(tmp, "w", encoding="utf-8") as stream:
            json.dump(
                value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False
            )
            stream.flush()
            os.fsync(stream.fileno())

    atomic_write(str(path), write)
    if os.name != "nt":
        directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


@asynccontextmanager
async def _file_lock(path: Path):
    """Lock a stable sibling inode, never the atomically replaced JSON inode.

    Nonblocking attempts keep the event loop responsive while another process
    holds the lock. Cancellation closes the descriptor. Never unlink this file:
    waiters must continue to coordinate through the same inode.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as stream:
        if os.name == "nt":
            import msvcrt

            if stream.seek(0, os.SEEK_END) == 0:
                stream.write(b"\0")
                stream.flush()

            def acquire():
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)

            def release():
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            def acquire():
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

            def release():
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

        while True:
            try:
                acquire()
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                await asyncio.sleep(0.01)
        try:
            yield
        finally:
            release()


def _record(value, key: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigurationError(f"Malformed configuration record: {key}")
    return copy.deepcopy(value)


def _opensearch_missing_document(exc) -> bool:
    # A missing index is a storage failure, not evidence that an identity is new.
    return isinstance(exc.info, dict) and exc.info.get("found") is False


def _check_search_response(response: dict) -> list:
    if (
        response.get("timed_out") is not False
        or response.get("_shards", {}).get("failed") != 0
    ):
        raise ConfigurationError("Incomplete configuration export from OpenSearch")
    hits = response.get("hits", {}).get("hits")
    if not isinstance(hits, list):
        raise ConfigurationError("Malformed configuration export from OpenSearch")
    return hits


class ConfigurationStorage:
    """Small metadata store with immediate writes and strict point reads.

    ``all_rows`` returns a complete ``dict[id, value]`` for offline migration.
    Missing records return None; malformed rows and backend failures always raise.
    """

    def __init__(self, backend: str, working_dir: str):
        if backend not in BACKENDS:
            raise ValueError(
                f"Unsupported configuration storage {backend!r}; choose {BACKENDS}"
            )
        self.backend = backend
        self.path = Path(working_dir) / "configuration.json"
        self.client = None
        self.manager = None
        self.lock = asyncio.Lock()

    async def initialize(self):
        async with self.lock:
            if self.backend == "JsonKVStorage":
                await self.all_rows()
                return
            if self.client is not None:
                return
            if self.backend == "PGKVStorage":
                from ontorag.kg.postgres_impl import ClientManager
            elif self.backend == "MongoKVStorage":
                from ontorag.kg.mongo_impl import ClientManager
            else:
                from ontorag.kg.opensearch_impl import ClientManager
            self.manager = ClientManager
            self.client = await ClientManager.get_client()
            try:
                if self.backend == "PGKVStorage":
                    await self.client.execute(
                        "CREATE TABLE IF NOT EXISTS ONTORAG_CONFIGURATION "
                        "(id TEXT PRIMARY KEY, value JSONB NOT NULL)"
                    )
                elif self.backend == "OpenSearchKVStorage":
                    from opensearchpy import RequestError

                    if not await self.client.indices.exists(index=CONTAINER):
                        try:
                            result = await self.client.indices.create(
                                index=CONTAINER,
                                body={
                                    "mappings": {
                                        "properties": {
                                            "value": {
                                                "type": "object",
                                                "enabled": False,
                                            }
                                        }
                                    }
                                },
                            )
                            if result.get("acknowledged") is not True:
                                raise ConfigurationError(
                                    "Configuration index creation was not acknowledged"
                                )
                        except RequestError as exc:
                            if exc.error != "resource_already_exists_exception":
                                raise
            except BaseException:
                await self._release_client()
                raise

    async def _release_client(self):
        if self.client is not None:
            client, self.client = self.client, None
            await self.manager.release_client(client)

    async def finalize(self):
        async with self.lock:
            await self._release_client()

    def _require_client(self):
        if self.backend != "JsonKVStorage" and self.client is None:
            raise ConfigurationError("Configuration storage is not initialized")

    async def get(self, key: str):
        self._require_client()
        if self.backend == "JsonKVStorage":
            value = read_json(self.path).get(key, _MISSING)
        elif self.backend == "PGKVStorage":
            row = await self.client.query(
                "SELECT value FROM ONTORAG_CONFIGURATION WHERE id=$1", [key]
            )
            value = (
                self._row_value(row, key, postgres=True)
                if row is not None
                else _MISSING
            )
        elif self.backend == "MongoKVStorage":
            row = await self.client[CONTAINER].find_one({"_id": key})
            value = self._row_value(row, key) if row is not None else _MISSING
        else:
            from opensearchpy import NotFoundError

            try:
                row = await self.client.get(index=CONTAINER, id=key)
            except NotFoundError as exc:
                if not _opensearch_missing_document(exc):
                    raise
                value = _MISSING
            else:
                value = self._row_value(row.get("_source"), key)
        return None if value is _MISSING else _record(value, key)

    @staticmethod
    def _row_value(row, key, *, postgres=False):
        if not isinstance(row, dict) or "value" not in row:
            raise ConfigurationError(f"Malformed configuration record: {key}")
        value = row["value"]
        if postgres and isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError as exc:
                raise ConfigurationError(
                    f"Malformed configuration record: {key}"
                ) from exc
        return _record(value, key)

    async def put(self, key: str, value: dict):
        self._require_client()
        value = _record(value, key)
        # Reject non-JSON input before the first mutation on any backend.
        encoded = json.dumps(value, allow_nan=False)
        if self.backend == "JsonKVStorage":
            async with self.lock:
                async with _file_lock(self.path.with_suffix(".json.lock")):
                    rows = read_json(self.path)
                    rows[key] = value
                    write_json(self.path, rows)
                    if await self.get(key) != value:
                        raise ConfigurationError(
                            f"Configuration write could not be verified: {key}"
                        )
            return
        if self.backend == "PGKVStorage":
            await self.client.execute(
                "INSERT INTO ONTORAG_CONFIGURATION (id,value) VALUES ($1,$2::jsonb) "
                "ON CONFLICT (id) DO UPDATE SET value=EXCLUDED.value",
                {"id": key, "value": encoded},
            )
        elif self.backend == "MongoKVStorage":
            result = await self.client[CONTAINER].replace_one(
                {"_id": key}, {"_id": key, "value": value}, upsert=True
            )
            if not result.acknowledged:
                raise ConfigurationError("Configuration write was not acknowledged")
        else:
            result = await self.client.index(
                index=CONTAINER, id=key, body={"value": value}, refresh="wait_for"
            )
            if result.get("_shards", {}).get("failed", 0):
                raise ConfigurationError(
                    "Configuration write failed on an OpenSearch shard"
                )
        if await self.get(key) != value:
            raise ConfigurationError(
                f"Configuration write could not be verified: {key}"
            )

    async def put_if_absent(self, key: str, value: dict) -> dict:
        """Claim a new identity without ever replacing an existing record.

        Return the actual stored value, which may be a competing claimant's
        value. The caller must compare it to its proposed identity/baseline.
        """
        self._require_client()
        value = _record(value, key)
        encoded = json.dumps(value, allow_nan=False)
        if self.backend == "JsonKVStorage":
            async with self.lock:
                async with _file_lock(self.path.with_suffix(".json.lock")):
                    rows = read_json(self.path)
                    if key not in rows:
                        rows[key] = value
                        write_json(self.path, rows)
                    stored = await self.get(key)
        elif self.backend == "PGKVStorage":
            await self.client.execute(
                "INSERT INTO ONTORAG_CONFIGURATION (id,value) VALUES ($1,$2::jsonb) "
                "ON CONFLICT (id) DO NOTHING",
                {"id": key, "value": encoded},
            )
            stored = await self.get(key)
        elif self.backend == "MongoKVStorage":
            from pymongo.errors import DuplicateKeyError

            try:
                result = await self.client[CONTAINER].update_one(
                    {"_id": key}, {"$setOnInsert": {"value": value}}, upsert=True
                )
                if not result.acknowledged:
                    raise ConfigurationError("Configuration claim was not acknowledged")
            except DuplicateKeyError:
                # Concurrent upserts can race on the unique _id index.
                pass
            stored = await self.get(key)
        else:
            from opensearchpy import ConflictError

            try:
                result = await self.client.index(
                    index=CONTAINER,
                    id=key,
                    body={"value": value},
                    op_type="create",
                    refresh="wait_for",
                )
                if result.get("_shards", {}).get("failed", 0):
                    raise ConfigurationError(
                        "Configuration claim failed on an OpenSearch shard"
                    )
            except ConflictError:
                pass
            stored = await self.get(key)
        if stored is None:
            raise ConfigurationError(
                f"Configuration claim could not be verified: {key}"
            )
        return stored

    async def delete(self, key: str):
        self._require_client()
        if self.backend == "JsonKVStorage":
            async with self.lock:
                async with _file_lock(self.path.with_suffix(".json.lock")):
                    rows = read_json(self.path)
                    rows.pop(key, None)
                    write_json(self.path, rows)
                    if await self.get(key) is not None:
                        raise ConfigurationError(
                            f"Configuration deletion could not be verified: {key}"
                        )
            return
        if self.backend == "PGKVStorage":
            await self.client.execute(
                "DELETE FROM ONTORAG_CONFIGURATION WHERE id=$1", {"id": key}
            )
        elif self.backend == "MongoKVStorage":
            result = await self.client[CONTAINER].delete_one({"_id": key})
            if not result.acknowledged:
                raise ConfigurationError("Configuration deletion was not acknowledged")
        else:
            from opensearchpy import NotFoundError

            try:
                result = await self.client.delete(
                    index=CONTAINER, id=key, refresh="wait_for"
                )
                if result.get("_shards", {}).get("failed", 0):
                    raise ConfigurationError(
                        "Configuration deletion failed on an OpenSearch shard"
                    )
            except NotFoundError as exc:
                if not _opensearch_missing_document(exc) and not (
                    isinstance(exc.info, dict) and exc.info.get("result") == "not_found"
                ):
                    raise
        if await self.get(key) is not None:
            raise ConfigurationError(
                f"Configuration deletion could not be verified: {key}"
            )

    async def all_rows(self) -> dict[str, dict]:
        """Export all configuration rows, or raise if any row/read is incomplete."""
        self._require_client()
        if self.backend == "JsonKVStorage":
            return {
                key: _record(value, key) for key, value in read_json(self.path).items()
            }
        if self.backend == "PGKVStorage":
            rows = await self.client.query(
                "SELECT id, value FROM ONTORAG_CONFIGURATION", multirows=True
            )
            if not isinstance(rows, list):
                raise ConfigurationError(
                    "Incomplete configuration export from PostgreSQL"
                )
            return self._export_rows(rows, "id", postgres=True)
        if self.backend == "MongoKVStorage":
            cursor = self.client[CONTAINER].find({})
            try:
                rows = [row async for row in cursor]
            finally:
                await cursor.close()
            return self._export_rows(rows, "_id")
        return await self._opensearch_rows()

    def _export_rows(self, rows, id_field, *, postgres=False):
        result = {}
        for row in rows:
            key = row.get(id_field) if isinstance(row, dict) else None
            if not isinstance(key, str) or key in result:
                raise ConfigurationError(
                    "Malformed or duplicate configuration record identifier"
                )
            result[key] = self._row_value(row, key, postgres=postgres)
        return result

    async def _opensearch_rows(self):
        result = {}
        scroll_id = None
        try:
            response = await self.client.search(
                index=CONTAINER,
                scroll="1m",
                size=500,
                body={
                    "query": {"match_all": {}},
                    "sort": ["_doc"],
                    "track_total_hits": True,
                },
                params={"allow_partial_search_results": "false"},
            )
            scroll_id = response.get("_scroll_id")
            total = response.get("hits", {}).get("total")
            if not isinstance(total, dict) or total.get("relation") != "eq":
                raise ConfigurationError(
                    "Incomplete configuration export from OpenSearch"
                )
            while True:
                hits = _check_search_response(response)
                for hit in hits:
                    key = hit.get("_id")
                    if not isinstance(key, str) or key in result:
                        raise ConfigurationError(
                            "Malformed or duplicate configuration record identifier"
                        )
                    result[key] = self._row_value(hit.get("_source"), key)
                if not hits:
                    break
                if not scroll_id:
                    raise ConfigurationError(
                        "Missing configuration export scroll cursor"
                    )
                response = await self.client.scroll(scroll_id=scroll_id, scroll="1m")
                scroll_id = response.get("_scroll_id", scroll_id)
            if len(result) != total.get("value"):
                raise ConfigurationError(
                    "Incomplete configuration export from OpenSearch"
                )
            return result
        finally:
            if scroll_id:
                await self.client.clear_scroll(scroll_id=scroll_id)
