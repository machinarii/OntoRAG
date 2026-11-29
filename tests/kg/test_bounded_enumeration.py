"""Strict enumeration used by startup evidence probes and offline inventory."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ontorag.base import BaseGraphStorage
from ontorag.exceptions import StorageCapabilityError, StorageControlPlaneError
from ontorag.kg.neo4j_impl import Neo4JStorage
from ontorag.kg.memgraph_impl import MemgraphStorage
from ontorag.kg.mongo_impl import MongoGraphStorage
from ontorag.kg.opensearch_impl import OpenSearchGraphStorage, OpenSearchKVStorage
from ontorag.kg.postgres_impl import PGGraphStorage, PGKVStorage
from ontorag.kg.pgtable_impl import PGTableGraphStorage
from ontorag.kg.redis_impl import RedisKVStorage

pytestmark = [pytest.mark.offline, pytest.mark.asyncio]


class Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.reads = 0
        self.close = AsyncMock()
        self.consume = AsyncMock()

    def sort(self, *args):
        return self

    def __aiter__(self):
        async def iterate():
            for row in self.rows:
                self.reads += 1
                if isinstance(row, Exception):
                    raise row
                yield row

        return iterate()


@pytest.mark.parametrize("method", ["iter_labels", "iter_edges"])
async def test_base_refuses_unbounded_fallback(method):
    with pytest.raises(StorageCapabilityError):
        await anext(getattr(BaseGraphStorage, method)(SimpleNamespace(), 1))


@pytest.mark.parametrize("cls", [Neo4JStorage, MemgraphStorage])
@pytest.mark.parametrize("method", ["iter_labels", "iter_edges"])
async def test_cypher_cursor_is_bounded_and_closed_on_early_stop(cls, method):
    store = cls.__new__(cls)
    store._DATABASE = "synthetic"
    store._get_workspace_label = lambda: "workspace"
    row = {
        "label": "A",
        "source": "A",
        "target": "B",
        "properties": {"source_id": "chunk-1"},
    }
    cursor = Cursor([row] * 5)
    session = SimpleNamespace(run=AsyncMock(return_value=cursor))

    @asynccontextmanager
    async def opened(**kwargs):
        yield session

    store._driver = SimpleNamespace(session=MagicMock(side_effect=opened))
    iterator = getattr(store, method)(2)
    assert len(await anext(iterator)) == 2
    assert cursor.reads == 2
    await iterator.aclose()
    cursor.consume.assert_awaited_once()
    assert store._driver.session.call_args.kwargs["fetch_size"] == 2
    if method == "iter_edges":
        assert "-[r]->" in session.run.call_args.args[0]


@pytest.mark.parametrize("method", ["iter_labels", "iter_edges"])
async def test_mongo_graph_cursor_is_bounded_and_closed_on_failure(method):
    store = MongoGraphStorage.__new__(MongoGraphStorage)
    row = {"_id": "A", "source_node_id": "A", "target_node_id": "B"}
    cursor = Cursor([row, OSError("synthetic cursor failure")])
    store.collection = store.edge_collection = SimpleNamespace(
        find=MagicMock(return_value=cursor)
    )
    iterator = getattr(store, method)(1)
    assert len(await anext(iterator)) == 1
    with pytest.raises(OSError):
        await anext(iterator)
    cursor.close.assert_awaited_once()
    assert store.collection.find.call_args.kwargs["batch_size"] == 1


def os_store(cls, pages):
    store = cls.__new__(cls)
    store._index_ready = store._indices_ready = True
    store._index_name = "workspace-kv"
    store._nodes_index = "workspace-nodes"
    store._edges_index = "workspace-edges"
    store._flush_lock = asyncio.Lock()
    store._pending_upserts = {}
    store._pending_kv_deletes = set()
    store.client = SimpleNamespace(
        indices=SimpleNamespace(
            refresh=AsyncMock(return_value={"_shards": {"failed": 0}})
        ),
        create_pit=AsyncMock(return_value={"pit_id": "pit"}),
        delete_pit=AsyncMock(),
        search=AsyncMock(side_effect=pages),
    )
    return store


def page(rows):
    return {
        "timed_out": False,
        "_shards": {"failed": 0},
        "hits": {
            "hits": [
                {"_id": key, "_source": value, "sort": [key]} for key, value in rows
            ]
        },
    }


def iterator(store, method, size=1):
    return (
        store.iter_rows(page_size=size)
        if method == "iter_rows"
        else getattr(store, method)(size)
    )


@pytest.mark.parametrize(
    "cls,method",
    [
        (OpenSearchKVStorage, "iter_rows"),
        (OpenSearchGraphStorage, "iter_labels"),
        (OpenSearchGraphStorage, "iter_edges"),
    ],
)
async def test_opensearch_scan_bounded_and_closes_pit_on_early_stop(cls, method):
    row = {"source_node_id": "A", "target_node_id": "B", "source_id": "chunk"}
    store = os_store(cls, [page([("A", row)]), page([])])
    gen = iterator(store, method)
    result = await anext(gen)
    if method == "iter_edges":
        assert result[0]["source"] == "A" and result[0]["target"] == "B"
    await gen.aclose()
    store.client.delete_pit.assert_awaited_once()
    call = store.client.search.call_args.kwargs
    assert call["body"]["size"] == 1
    assert call["params"]["allow_partial_search_results"] == "false"


@pytest.mark.parametrize("fault", ["unready", "timeout", "shard", "malformed"])
@pytest.mark.parametrize(
    "cls,method",
    [
        (OpenSearchKVStorage, "iter_rows"),
        (OpenSearchGraphStorage, "iter_labels"),
        (OpenSearchGraphStorage, "iter_edges"),
    ],
)
async def test_opensearch_cannot_report_partial_storage_as_empty(cls, method, fault):
    response = page([])
    if fault == "timeout":
        response["timed_out"] = True
    if fault == "shard":
        response["_shards"]["failed"] = 1
    if fault == "malformed":
        response = {"hits": {"hits": []}}
    store = os_store(cls, [response])
    if fault == "unready":
        store._index_ready = store._indices_ready = False
    with pytest.raises(StorageControlPlaneError):
        await anext(iterator(store, method))
    if fault != "unready":
        store.client.delete_pit.assert_awaited_once()


async def test_opensearch_kv_overlay_keeps_pending_writes_and_deletes():
    store = os_store(
        OpenSearchKVStorage,
        [page([("a", {"value": "old"}), ("b", {"value": "delete"})])],
    )
    store._pending_upserts = {"a": {"value": "new"}, "c": {"value": "pending"}}
    store._pending_kv_deletes = {"b"}
    rows = [row async for row in store.iter_rows(page_size=3)]
    assert {row["_id"]: row["value"] for row in rows} == {"a": "new", "c": "pending"}


@pytest.mark.parametrize("cls", [PGGraphStorage, PGTableGraphStorage])
@pytest.mark.parametrize("method", ["iter_labels", "iter_edges"])
async def test_postgres_graph_strict_queries_reject_incomplete_results(cls, method):
    store = cls.__new__(cls)
    store.graph_name = "graph"
    store.workspace = "ws"
    store.namespace = "graph"
    db = SimpleNamespace(query=AsyncMock(return_value=None))
    store.db = db

    async def retry(fn):
        return await fn()

    store._with_retry = retry
    with pytest.raises(StorageControlPlaneError):
        await anext(getattr(store, method)(2))
    assert db.query.call_args.kwargs["multirows"] is True


async def test_pg_kv_keyset_paging_is_bounded_and_preserves_shaping():
    store = PGKVStorage.__new__(PGKVStorage)
    store.namespace = "text_chunks"
    store.workspace = "ws"
    store.db = SimpleNamespace(
        query=AsyncMock(side_effect=[[{"id": "a"}, {"id": "b"}], [{"id": "c"}]])
    )
    store.get_by_ids = AsyncMock(
        side_effect=lambda ids: [{"content": key} for key in ids]
    )
    rows = [row async for row in store.iter_rows(page_size=2)]
    assert [row["_id"] for row in rows] == ["a", "b", "c"]
    assert [call.args[1] for call in store.db.query.call_args_list] == [
        ["ws", None, 2],
        ["ws", "b", 2],
    ]


async def test_pg_kv_failure_cannot_look_like_empty_storage():
    store = PGKVStorage.__new__(PGKVStorage)
    store.namespace = "text_chunks"
    store.workspace = "ws"
    store.db = SimpleNamespace(query=AsyncMock(return_value=None))
    with pytest.raises(StorageControlPlaneError):
        await anext(store.iter_rows())


async def test_redis_oversized_scan_pages_use_bounded_reads():
    store = RedisKVStorage.__new__(RedisKVStorage)
    store.final_namespace = "ws:chunks"
    redis = SimpleNamespace(
        scan=AsyncMock(return_value=(0, [f"ws:chunks:{n}" for n in range(7)]))
    )

    @asynccontextmanager
    async def connection():
        yield redis

    store._get_redis_connection = connection
    store.get_by_ids = AsyncMock(
        side_effect=lambda ids: [{"content": key} for key in ids]
    )
    assert len([row async for row in store.iter_rows(page_size=2)]) == 7
    assert all(len(call.args[0]) <= 2 for call in store.get_by_ids.call_args_list)


@pytest.mark.parametrize("cls", [PGGraphStorage, PGTableGraphStorage])
@pytest.mark.parametrize("method", ["iter_labels", "iter_edges"])
async def test_postgres_graph_valid_pages_preserve_attribution(cls, method):
    store = cls.__new__(cls)
    store.graph_name = "graph"
    store.workspace = "ws"
    store.namespace = "graph"
    if method == "iter_labels":
        row = {"label" if cls is PGGraphStorage else "id": "A"}
    elif cls is PGGraphStorage:
        row = {"source": "A", "target": "B", "properties": '{"source_id":"chunk-1"}'}
    else:
        row = {"src_id": "A", "tgt_id": "B", "properties": '{"source_id":"chunk-1"}'}
    store.db = SimpleNamespace(query=AsyncMock(side_effect=[[row], []]))

    async def retry(fn):
        return await fn()

    store._with_retry = retry
    batches = [batch async for batch in getattr(store, method)(1)]
    assert batches == (
        [["A"]]
        if method == "iter_labels"
        else [[{"source": "A", "target": "B", "source_id": "chunk-1"}]]
    )


@pytest.mark.parametrize(
    "cls",
    [
        Neo4JStorage,
        MemgraphStorage,
        MongoGraphStorage,
        PGGraphStorage,
        PGTableGraphStorage,
        OpenSearchGraphStorage,
    ],
)
@pytest.mark.parametrize("method", ["iter_labels", "iter_edges"])
async def test_graph_batch_size_rejected_before_backend_access(cls, method):
    with pytest.raises(ValueError, match="positive"):
        await anext(getattr(cls.__new__(cls), method)(0))
