"""Vector emptiness is positive evidence: backend failures must remain errors."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ontorag.exceptions import StorageCapabilityError
from ontorag.kg.faiss_impl import FaissVectorDBStorage
from ontorag.kg.milvus_impl import MilvusVectorDBStorage
from ontorag.kg.mongo_impl import MongoVectorDBStorage
from ontorag.kg.nano_vector_db_impl import NanoVectorDBStorage
from ontorag.kg.noop_vector_db_impl import NoopVectorDBStorage
from ontorag.kg.opensearch_impl import OpenSearchVectorDBStorage
from ontorag.kg.postgres_impl import PGVectorStorage
from ontorag.kg.qdrant_impl import QdrantVectorDBStorage

pytestmark = pytest.mark.offline

CLASSES = [
    NanoVectorDBStorage,
    FaissVectorDBStorage,
    MongoVectorDBStorage,
    PGVectorStorage,
    OpenSearchVectorDBStorage,
    MilvusVectorDBStorage,
    QdrantVectorDBStorage,
]


def make_storage(cls, populated=False):
    storage = object.__new__(cls)
    storage.workspace = "alpha"
    storage.namespace = "chunks"
    storage._flush_lock = asyncio.Lock()
    storage._storage_lock = asyncio.Lock()
    storage._pending_upserts = {}
    storage._unsaved_upserts = {}
    storage._pending_vector_docs = {}
    storage.final_namespace = "vectors"
    if cls is NanoVectorDBStorage:
        storage._client = SimpleNamespace(
            _NanoVectorDB__storage={"data": [{"id": "a"}] if populated else []}
        )
        storage._reload_client_from_disk_locked = MagicMock()
    elif cls is FaissVectorDBStorage:
        storage._id_to_meta = {1: {}} if populated else {}
        storage._reload_index_from_disk_locked = MagicMock()
    elif cls is MongoVectorDBStorage:
        storage._data = SimpleNamespace(
            count_documents=AsyncMock(return_value=int(populated))
        )
    elif cls is PGVectorStorage:
        storage.table_name = "vectors"
        storage.db = SimpleNamespace(
            query=AsyncMock(return_value={"has_data": populated})
        )
    elif cls is OpenSearchVectorDBStorage:
        storage._index_name = "vectors"
        storage._index_ready = True
        storage.client = SimpleNamespace(
            indices=SimpleNamespace(
                exists=AsyncMock(return_value=True),
                refresh=AsyncMock(return_value={"_shards": {"failed": 0}}),
            ),
            count=AsyncMock(
                return_value={"count": int(populated), "_shards": {"failed": 0}}
            ),
        )
    elif cls is MilvusVectorDBStorage:
        storage._ensure_collection_loaded = MagicMock()
        storage._client = SimpleNamespace(
            query=MagicMock(return_value=[{"id": "a"}] if populated else [])
        )
    else:
        storage.effective_workspace = "alpha"
        storage._client = SimpleNamespace(
            scroll=MagicMock(return_value=([{"id": "a"}] if populated else [], None))
        )
    return storage


@pytest.mark.parametrize("cls", CLASSES)
@pytest.mark.parametrize("populated", [False, True])
async def test_empty_means_no_committed_rows(cls, populated):
    storage = make_storage(cls, populated)
    assert await storage.is_empty() is not populated


@pytest.mark.parametrize("cls", CLASSES)
async def test_pending_writes_prevent_empty_verdict(cls):
    storage = make_storage(cls)
    storage._pending_upserts["new"] = object()
    storage._pending_vector_docs["new"] = object()
    assert await storage.is_empty() is False


@pytest.mark.parametrize("cls", CLASSES)
async def test_read_failures_propagate(cls):
    storage = make_storage(cls)
    failure = OSError("synthetic storage unavailable")
    if cls is NanoVectorDBStorage:
        storage._reload_client_from_disk_locked.side_effect = failure
    elif cls is FaissVectorDBStorage:
        storage._reload_index_from_disk_locked.side_effect = failure
    elif cls is MongoVectorDBStorage:
        storage._data.count_documents.side_effect = failure
    elif cls is PGVectorStorage:
        storage.db.query.side_effect = failure
    elif cls is OpenSearchVectorDBStorage:
        storage.client.indices.exists.side_effect = failure
    elif cls is MilvusVectorDBStorage:
        storage._client.query.side_effect = failure
    else:
        storage._client.scroll.side_effect = failure
    with pytest.raises(OSError, match="synthetic"):
        await storage.is_empty()


async def test_postgres_scopes_by_workspace():
    storage = make_storage(PGVectorStorage)
    await storage.is_empty()
    query, params = storage.db.query.await_args.args
    assert "WHERE workspace=$1" in query
    assert params == ["alpha"]


async def test_qdrant_scopes_by_workspace():
    storage = make_storage(QdrantVectorDBStorage)
    await storage.is_empty()
    query = storage._client.scroll.call_args.kwargs
    assert query["scroll_filter"].must[0].key == "workspace_id"
    assert query["scroll_filter"].must[0].match.value == "alpha"
    assert query["limit"] == 1


async def test_opensearch_missing_index_is_confirmed_live():
    storage = make_storage(OpenSearchVectorDBStorage)
    storage.client.indices.exists.return_value = False
    assert await storage.is_empty() is True
    storage.client.count.assert_not_awaited()


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"count": 0},
        {"count": 0, "_shards": {"failed": 1}},
        {"count": False, "_shards": {"failed": 0}},
    ],
)
async def test_opensearch_incomplete_count_is_not_empty(response):
    storage = make_storage(OpenSearchVectorDBStorage)
    storage.client.count.return_value = response
    with pytest.raises(RuntimeError):
        await storage.is_empty()


async def test_noop_declines_question():
    with pytest.raises(StorageCapabilityError):
        await object.__new__(NoopVectorDBStorage).is_empty()


@pytest.mark.parametrize("cls", [NanoVectorDBStorage, FaissVectorDBStorage])
async def test_unsaved_redo_records_prevent_empty_verdict(cls):
    storage = make_storage(cls)
    storage._unsaved_upserts["redo"] = object()
    assert await storage.is_empty() is False


async def test_opensearch_partial_refresh_does_not_prove_emptiness():
    storage = make_storage(OpenSearchVectorDBStorage)
    storage.client.indices.refresh.return_value = {"_shards": {"failed": 1}}
    with pytest.raises(RuntimeError, match="refresh"):
        await storage.is_empty()
    storage.client.count.assert_not_awaited()
