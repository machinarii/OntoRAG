"""Configuration backends must prove durable writes and complete reads."""

from __future__ import annotations

import asyncio
import copy
import json
import multiprocessing
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from opensearchpy import NotFoundError

from ontorag.configuration_storage import (
    BACKENDS,
    CONTAINER,
    ConfigurationError,
    ConfigurationStorage,
    read_json,
)

pytestmark = pytest.mark.offline


@pytest.fixture(params=BACKENDS)
def backend(request, tmp_path, monkeypatch):
    store = ConfigurationStorage(request.param, str(tmp_path))
    rows = {}
    client = MagicMock()
    manager = SimpleNamespace(
        get_client=AsyncMock(return_value=client), release_client=AsyncMock()
    )
    if request.param == "PGKVStorage":

        async def query(sql, params=None, multirows=False):
            if multirows:
                return [
                    {"id": key, "value": json.dumps(value)}
                    for key, value in rows.items()
                ]
            return {"value": json.dumps(rows[params[0]])} if params[0] in rows else None

        async def execute(sql, data=None):
            if sql.startswith("INSERT"):
                assert list(data) == ["id", "value"]
                if "DO NOTHING" not in sql or data["id"] not in rows:
                    rows[data["id"]] = json.loads(data["value"])
            elif sql.startswith("DELETE"):
                rows.pop(data["id"], None)

        client.query = AsyncMock(side_effect=query)
        client.execute = AsyncMock(side_effect=execute)
        module = "postgres_impl"
    elif request.param == "MongoKVStorage":
        collection = MagicMock()
        client.__getitem__.side_effect = lambda name: (
            collection if name == CONTAINER else None
        )

        async def find_one(criteria):
            key = criteria["_id"]
            return (
                {"_id": key, "value": copy.deepcopy(rows[key])} if key in rows else None
            )

        async def replace_one(criteria, doc, *, upsert):
            assert upsert is True and criteria["_id"] == doc["_id"]
            rows[criteria["_id"]] = copy.deepcopy(doc["value"])
            return SimpleNamespace(acknowledged=True)

        async def delete_one(criteria):
            rows.pop(criteria["_id"], None)
            return SimpleNamespace(acknowledged=True)

        async def cursor():
            for key, value in rows.items():
                yield {"_id": key, "value": copy.deepcopy(value)}

        collection.find_one = AsyncMock(side_effect=find_one)
        collection.replace_one = AsyncMock(side_effect=replace_one)
        collection.delete_one = AsyncMock(side_effect=delete_one)

        async def update_one(criteria, update, *, upsert):
            assert upsert is True
            rows.setdefault(
                criteria["_id"], copy.deepcopy(update["$setOnInsert"]["value"])
            )
            return SimpleNamespace(acknowledged=True)

        collection.update_one = AsyncMock(side_effect=update_one)

        class Cursor:
            def __init__(self):
                self.iterator = cursor()

                async def close():
                    await self.iterator.aclose()

                self.close = AsyncMock(side_effect=close)

            def __aiter__(self):
                return self.iterator

        collection.find.side_effect = lambda criteria: Cursor()
        module = "mongo_impl"
    elif request.param == "OpenSearchKVStorage":
        client.indices.exists = AsyncMock(return_value=False)
        client.indices.create = AsyncMock(return_value={"acknowledged": True})

        async def get(*, index, id):
            assert index == CONTAINER
            if id not in rows:
                raise NotFoundError(404, "document_missing", {"found": False})
            return {"_source": {"value": copy.deepcopy(rows[id])}}

        async def index(*, index, id, body, refresh, op_type=None):
            assert index == CONTAINER and refresh == "wait_for"
            if op_type == "create" and id in rows:
                from opensearchpy import ConflictError

                raise ConflictError(409, "version_conflict_engine_exception")
            rows[id] = copy.deepcopy(body["value"])
            return {"_shards": {"failed": 0}}

        async def delete(*, index, id, refresh):
            assert index == CONTAINER and refresh == "wait_for"
            rows.pop(id, None)
            return {"_shards": {"failed": 0}}

        client.get = AsyncMock(side_effect=get)
        client.index = AsyncMock(side_effect=index)
        client.delete = AsyncMock(side_effect=delete)
        client.search = AsyncMock(side_effect=lambda **kw: _page(rows, total=len(rows)))
        client.scroll = AsyncMock(return_value=_page({}, total=0, cursor="last-cursor"))
        client.clear_scroll = AsyncMock()
        module = "opensearch_impl"
    else:
        module = None
    if module:
        monkeypatch.setitem(
            sys.modules, "ontorag.kg." + module, SimpleNamespace(ClientManager=manager)
        )
    return store, rows, client, manager


def _page(rows, *, total, cursor="first-cursor"):
    return {
        "_scroll_id": cursor,
        "timed_out": False,
        "_shards": {"failed": 0},
        "hits": {
            "total": {"value": total, "relation": "eq"},
            "hits": [
                {"_id": key, "_source": {"value": value}} for key, value in rows.items()
            ],
        },
    }


@pytest.mark.asyncio
async def test_roundtrip_export_delete_and_cleanup(backend):
    store, rows, client, manager = backend
    await store.initialize()
    await store.initialize()
    assert await store.get("absent") is None
    value = {"model": "example-embedding", "dimension": 128, "nested": {"a": 1}}
    await store.put("one", value)
    await store.put("two", {"workspace": "two"})
    value["nested"]["a"] = 9
    read = await store.get("one")
    assert read["nested"] == {"a": 1}
    read["nested"]["a"] = 10
    exported = await store.all_rows()
    assert exported == {
        "one": {"model": "example-embedding", "dimension": 128, "nested": {"a": 1}},
        "two": {"workspace": "two"},
    }
    await store.delete("one")
    await store.delete("absent")
    assert await store.get("one") is None
    await store.finalize()
    await store.finalize()
    if store.backend != "JsonKVStorage":
        manager.get_client.assert_awaited_once()
        manager.release_client.assert_awaited_once_with(client)
        with pytest.raises(ConfigurationError, match="not initialized"):
            await store.get("two")


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", [None, [], 12, "not an object"])
async def test_present_corrupt_rows_are_never_absence(backend, corrupt):
    store, rows, _, _ = backend
    await store.initialize()
    if store.backend == "JsonKVStorage":
        store.path.write_text(json.dumps({"bad": corrupt}))
    else:
        rows["bad"] = corrupt
    with pytest.raises(ConfigurationError):
        await store.get("bad")
    with pytest.raises(ConfigurationError):
        await store.all_rows()
    await store.finalize()


@pytest.mark.asyncio
async def test_invalid_input_cannot_mutate_storage(backend):
    store, _, _, _ = backend
    await store.initialize()
    for value in (None, [], {"not_json": object()}, {"not_json": float("nan")}):
        with pytest.raises((ConfigurationError, TypeError, ValueError)):
            await store.put("bad", value)
    assert await store.get("bad") is None
    await store.finalize()


@pytest.mark.asyncio
async def test_write_and_delete_verification_failures_raise(backend, monkeypatch):
    store, _, _, _ = backend
    await store.initialize()
    original_get = store.get
    monkeypatch.setattr(store, "get", AsyncMock(return_value=None))
    with pytest.raises(ConfigurationError, match="write could not be verified"):
        await store.put("one", {"value": 1})
    monkeypatch.setattr(store, "get", AsyncMock(return_value={"old": True}))
    with pytest.raises(ConfigurationError, match="deletion could not be verified"):
        await store.delete("one")
    monkeypatch.setattr(store, "get", original_get)
    await store.finalize()


@pytest.mark.asyncio
async def test_backend_failures_propagate(backend, monkeypatch):
    store, _, client, _ = backend
    await store.initialize()
    failure = OSError("synthetic backend failure")
    if store.backend == "JsonKVStorage":
        monkeypatch.setattr(
            "ontorag.configuration_storage.write_json", MagicMock(side_effect=failure)
        )
    elif store.backend == "PGKVStorage":
        client.execute.side_effect = failure
    elif store.backend == "MongoKVStorage":
        client[CONTAINER].replace_one.side_effect = failure
    else:
        client.index.side_effect = failure
    with pytest.raises(OSError) as caught:
        await store.put("one", {"value": 1})
    assert caught.value is failure
    await store.finalize()


@pytest.mark.asyncio
async def test_initialization_failure_releases_acquired_client(backend):
    store, _, client, manager = backend
    if store.backend not in ("PGKVStorage", "OpenSearchKVStorage"):
        return
    operation = (
        client.execute if store.backend == "PGKVStorage" else client.indices.create
    )
    operation.side_effect = RuntimeError("synthetic setup failure")
    with pytest.raises(RuntimeError, match="setup failure"):
        await store.initialize()
    assert store.client is None
    manager.release_client.assert_awaited_once_with(client)
    await store.finalize()
    manager.release_client.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_opensearch_index_is_not_missing_record(backend):
    store, _, client, _ = backend
    if store.backend != "OpenSearchKVStorage":
        return
    await store.initialize()
    failure = NotFoundError(
        404,
        "index_not_found_exception",
        {"error": {"type": "index_not_found_exception"}},
    )
    client.get.side_effect = failure
    with pytest.raises(NotFoundError):
        await store.get("one")
    client.delete.side_effect = failure
    with pytest.raises(NotFoundError):
        await store.delete("one")
    await store.finalize()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["timeout", "shard", "short", "corrupt"])
async def test_opensearch_export_never_accepts_partial_results_and_clears_cursor(
    backend, fault
):
    store, _, client, _ = backend
    if store.backend != "OpenSearchKVStorage":
        return
    await store.initialize()
    response = _page({"one": {"value": 1}}, total=1)
    if fault == "timeout":
        response["timed_out"] = True
    elif fault == "shard":
        response["_shards"]["failed"] = 1
    elif fault == "short":
        response["hits"]["total"]["value"] = 2
    else:
        response["hits"]["hits"][0]["_source"] = {}
    client.search.side_effect = None
    client.search.return_value = response
    with pytest.raises(ConfigurationError):
        await store.all_rows()
    client.clear_scroll.assert_awaited_once()
    await store.finalize()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["not json", "[]", '{"one":null}'])
async def test_json_initialization_rejects_corrupt_container(tmp_path, content):
    (tmp_path / "configuration.json").write_text(content)
    with pytest.raises(ConfigurationError):
        await ConfigurationStorage("JsonKVStorage", str(tmp_path)).initialize()


def _json_writer(directory, number, barrier):
    # Widen the read-modify-write race: atomic rename alone cannot prevent it.
    import time
    import ontorag.configuration_storage as module

    original_write = module.write_json

    def slow_write(*args):
        time.sleep(0.003)
        original_write(*args)

    module.write_json = slow_write
    barrier.wait(timeout=15)

    async def run():
        storage = module.ConfigurationStorage("JsonKVStorage", directory)
        await storage.initialize()
        winner = await storage.put_if_absent("$identity", {"winner": number})
        await storage.put(f"claim-{number}", winner)
        for i in range(12):
            await storage.put(f"{number}-{i}", {"worker": number})
        for i in range(0, 12, 2):
            await storage.delete(f"{number}-{i}")

    asyncio.run(run())


def test_json_cross_process_mutations_preserve_other_workspaces(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(4)
    processes = [
        ctx.Process(target=_json_writer, args=(str(tmp_path), n, barrier))
        for n in range(4)
    ]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=20)
            assert process.exitcode == 0
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join()
    rows = read_json(tmp_path / "configuration.json")
    winner = rows.pop("$identity")
    assert winner["winner"] in range(4)
    assert [rows.pop(f"claim-{n}") for n in range(4)] == [winner] * 4
    assert rows == {
        f"{n}-{i}": {"worker": n} for n in range(4) for i in range(1, 12, 2)
    }


@pytest.mark.asyncio
async def test_unacknowledged_writes_are_not_success(backend):
    store, _, client, _ = backend
    if store.backend not in ("MongoKVStorage", "OpenSearchKVStorage"):
        return
    await store.initialize()
    await store.put("one", {"value": 1})
    if store.backend == "MongoKVStorage":
        write = client[CONTAINER].replace_one
        delete = client[CONTAINER].delete_one
        write.return_value = delete.return_value = SimpleNamespace(acknowledged=False)
    else:
        write = client.index
        delete = client.delete
        write.return_value = delete.return_value = {"_shards": {"failed": 1}}
    write.side_effect = delete.side_effect = None
    with pytest.raises(ConfigurationError):
        await store.put("one", {"value": 1})
    with pytest.raises(ConfigurationError):
        await store.delete("absent")
    await store.finalize()


@pytest.mark.asyncio
async def test_missing_value_field_is_corruption(backend):
    store, _, client, _ = backend
    if store.backend == "JsonKVStorage":
        return
    await store.initialize()
    if store.backend == "PGKVStorage":
        operation = client.query
        value = {}
    elif store.backend == "MongoKVStorage":
        operation = client[CONTAINER].find_one
        value = {"_id": "one"}
    else:
        operation = client.get
        value = {"_source": {}}
    operation.side_effect = None
    operation.return_value = value
    with pytest.raises(ConfigurationError):
        await store.get("one")
    await store.finalize()


@pytest.mark.asyncio
async def test_mongo_export_closes_cursor_on_failure(backend):
    store, _, client, _ = backend
    if store.backend != "MongoKVStorage":
        return
    await store.initialize()

    class FailedCursor:
        close = AsyncMock()

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise OSError("synthetic cursor failure")

    cursor = FailedCursor()
    client[CONTAINER].find.side_effect = None
    client[CONTAINER].find.return_value = cursor
    with pytest.raises(OSError, match="cursor failure"):
        await store.all_rows()
    cursor.close.assert_awaited_once()
    await store.finalize()


@pytest.mark.asyncio
async def test_json_failed_replace_preserves_prior_configuration(tmp_path, monkeypatch):
    store = ConfigurationStorage("JsonKVStorage", str(tmp_path))
    await store.initialize()
    await store.put("one", {"value": 1})
    monkeypatch.setattr(
        "ontorag.file_atomic.os.replace",
        MagicMock(side_effect=OSError("synthetic disk failure")),
    )
    with pytest.raises(OSError, match="disk failure"):
        await store.put("two", {"value": 2})
    assert await store.all_rows() == {"one": {"value": 1}}
    assert not list(tmp_path.glob("configuration.json.tmp.*"))


@pytest.mark.asyncio
async def test_competing_identity_claims_preserve_first_value(backend):
    store, _, _, _ = backend
    await store.initialize()
    values = [{"identity": f"candidate-{n}"} for n in range(8)]
    results = await asyncio.gather(
        *(store.put_if_absent("$identity", value) for value in values)
    )
    actual = await store.get("$identity")
    assert actual in values
    assert results == [actual] * 8
    assert await store.put_if_absent("$identity", {"identity": "different"}) == actual
    assert await store.get("$identity") == actual
    await store.finalize()


@pytest.mark.asyncio
async def test_claim_requires_verified_existing_or_new_row(backend, monkeypatch):
    store, _, _, _ = backend
    await store.initialize()
    monkeypatch.setattr(store, "get", AsyncMock(return_value=None))
    with pytest.raises(ConfigurationError, match="claim could not be verified"):
        await store.put_if_absent("$identity", {"identity": "candidate"})
    await store.finalize()


@pytest.mark.asyncio
async def test_claim_never_replaces_corrupt_existing_row(backend):
    store, rows, _, _ = backend
    await store.initialize()
    if store.backend == "JsonKVStorage":
        store.path.write_text(json.dumps({"$identity": None}))
    else:
        rows["$identity"] = None
    with pytest.raises(ConfigurationError):
        await store.put_if_absent("$identity", {"identity": "candidate"})
    with pytest.raises(ConfigurationError):
        await store.get("$identity")
    await store.finalize()


@pytest.mark.asyncio
async def test_mongo_duplicate_key_claim_returns_winner(backend):
    store, rows, client, _ = backend
    if store.backend != "MongoKVStorage":
        return
    from pymongo.errors import DuplicateKeyError

    await store.initialize()
    rows["$identity"] = {"identity": "winner"}
    client[CONTAINER].update_one.side_effect = DuplicateKeyError(
        "synthetic duplicate _id"
    )
    assert await store.put_if_absent("$identity", {"identity": "loser"}) == {
        "identity": "winner"
    }
    await store.finalize()
