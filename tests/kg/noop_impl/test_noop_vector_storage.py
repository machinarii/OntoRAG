from unittest.mock import AsyncMock

import numpy as np
import pytest

from ontorag import OntoRAG, QueryParam
from ontorag.base import DocStatus
from ontorag.exceptions import StorageCapabilityError, VectorStorageEmptyError
from ontorag.kg import STORAGE_IMPLEMENTATIONS, STORAGES
from ontorag.kg.factory import get_storage_class
from ontorag.kg.noop_vector_db_impl import NoopVectorDBStorage
from ontorag.tools.rebuild_vdb import (
    rebuild_chunks_vdb,
    rebuild_entities_vdb,
    rebuild_relationships_vdb,
)
from ontorag.utils import EmbeddingFunc, compute_mdhash_id


EXTRACTION_RESULT = "\n".join(
    [
        "entity<|#|>Alice<|#|>person<|#|>A person",
        "entity<|#|>Bob<|#|>person<|#|>Another person",
        "relation<|#|>Alice<|#|>Bob<|#|>knows<|#|>Alice knows Bob",
        "<|COMPLETE|>",
    ]
)


class FailingEmbedding:
    def __init__(self) -> None:
        self.call_count = 0

    async def __call__(self, texts: list[str], **_: object) -> np.ndarray:
        self.call_count += 1
        raise AssertionError("NoopVectorDBStorage must not call embedding_func")


class DeterministicEmbedding:
    async def __call__(self, texts: list[str], **_: object) -> np.ndarray:
        vector = np.arange(1, 9, dtype=np.float32)
        return np.tile(vector, (len(texts), 1))


def make_storage(embedding: FailingEmbedding) -> NoopVectorDBStorage:
    return NoopVectorDBStorage(
        namespace="test_vectors",
        workspace="test_workspace",
        global_config={},
        embedding_func=EmbeddingFunc(
            embedding_dim=8,
            max_token_size=512,
            func=embedding,
        ),
        meta_fields={"content"},
    )


def test_noop_vector_storage_is_registered() -> None:
    assert (
        "NoopVectorDBStorage"
        in STORAGE_IMPLEMENTATIONS["VECTOR_STORAGE"]["implementations"]
    )
    assert STORAGES["NoopVectorDBStorage"] == ".kg.noop_vector_db_impl"
    assert get_storage_class("NoopVectorDBStorage") is NoopVectorDBStorage
    assert NoopVectorDBStorage.requires_embedding_func is False
    assert NoopVectorDBStorage.persists_vectors is False


@pytest.mark.offline
@pytest.mark.asyncio
async def test_noop_vector_storage_contract_never_embeds() -> None:
    embedding = FailingEmbedding()
    storage = make_storage(embedding)

    await storage.initialize()
    await storage.upsert({"id-1": {"content": "alpha"}})
    await storage.delete(["id-1"])
    await storage.delete_entity("Entity")
    await storage.delete_entity_relation("Entity")
    await storage.index_done_callback()
    await storage.drop_pending_index_ops()

    assert await storage.get_by_id("id-1") is None
    assert await storage.get_by_ids(["id-1", "id-2"]) == [None, None]
    assert await storage.get_vectors_by_ids(["id-1"]) == {}
    assert await storage.drop() == {
        "status": "success",
        "message": "Noop vector storage contains no data",
    }
    assert embedding.call_count == 0

    with pytest.raises(RuntimeError, match="ontorag-rebuild-vdb"):
        await storage.query("question", top_k=5)

    await storage.finalize()


@pytest.mark.offline
@pytest.mark.asyncio
async def test_graph_only_ontorag_initializes_without_embedding_func(tmp_path) -> None:
    rag = OntoRAG(
        working_dir=str(tmp_path),
        vector_storage="NoopVectorDBStorage",
        llm_model_func=AsyncMock(return_value=""),
        embedding_func=None,
    )

    await rag.initialize_storages()

    assert isinstance(rag.entities_vdb, NoopVectorDBStorage)
    assert isinstance(rag.relationships_vdb, NoopVectorDBStorage)
    assert isinstance(rag.chunks_vdb, NoopVectorDBStorage)

    await rag.finalize_storages()


@pytest.mark.offline
@pytest.mark.asyncio
async def test_graph_only_query_reports_vector_storage_failure(tmp_path) -> None:
    rag = OntoRAG(
        working_dir=str(tmp_path),
        vector_storage="NoopVectorDBStorage",
        llm_model_func=AsyncMock(return_value=""),
        embedding_func=None,
    )
    await rag.initialize_storages()

    with pytest.raises(StorageCapabilityError) as exc:
        await rag.aquery_llm("question", QueryParam(mode="naive"))

    assert "NoopVectorDBStorage" in str(exc.value)
    assert "persistent vector storage" in str(exc.value)
    assert "ontorag-rebuild-vdb" in str(exc.value)
    await rag.finalize_storages()


@pytest.mark.offline
@pytest.mark.asyncio
async def test_graph_only_bypass_query_remains_available(tmp_path) -> None:
    rag = OntoRAG(
        working_dir=str(tmp_path),
        vector_storage="NoopVectorDBStorage",
        llm_model_func=AsyncMock(return_value="direct answer"),
        embedding_func=None,
    )
    await rag.initialize_storages()

    result = await rag.aquery_llm(
        "question",
        QueryParam(mode="bypass", stream=False),
    )

    assert result["llm_response"]["content"] == "direct answer"
    await rag.finalize_storages()


@pytest.mark.offline
@pytest.mark.asyncio
async def test_graph_only_normal_ingestion_rebuilds_into_nano_vector_storage(
    tmp_path,
) -> None:
    workspace = f"graph-only-{tmp_path.name}"
    failing_embedding = FailingEmbedding()
    graph_only_rag = OntoRAG(
        working_dir=str(tmp_path),
        workspace=workspace,
        vector_storage="NoopVectorDBStorage",
        llm_model_func=AsyncMock(return_value=EXTRACTION_RESULT),
        embedding_func=EmbeddingFunc(
            embedding_dim=8,
            max_token_size=512,
            func=failing_embedding,
        ),
        entity_extract_max_gleaning=0,
        # EXTRACTION_RESULT is delimiter-formatted, so the parser must be too.
        # The field otherwise defaults from ENTITY_EXTRACTION_USE_JSON, which
        # env.example ships as true -- leaving it ambient makes the assertions
        # below depend on the developer's .env.
        entity_extraction_use_json=False,
    )
    await graph_only_rag.initialize_storages()
    await graph_only_rag.ainsert("Alice knows Bob.", file_paths="example.txt")

    processed_docs = await graph_only_rag.doc_status.get_docs_by_statuses(
        [DocStatus.PROCESSED]
    )
    assert len(processed_docs) == 1
    doc_id, doc_status = next(iter(processed_docs.items()))
    chunk_ids = doc_status.chunks_list
    assert await graph_only_rag.full_docs.get_by_id(doc_id) is not None
    assert len(chunk_ids) == 1
    assert await graph_only_rag.text_chunks.get_by_id(chunk_ids[0]) is not None
    assert await graph_only_rag.chunk_entity_relation_graph.has_node("Alice")
    assert await graph_only_rag.chunk_entity_relation_graph.has_node("Bob")
    assert await graph_only_rag.chunk_entity_relation_graph.has_edge("Alice", "Bob")
    assert failing_embedding.call_count == 0
    await graph_only_rag.finalize_storages()

    def make_indexed_rag():
        return OntoRAG(
            working_dir=str(tmp_path),
            workspace=workspace,
            vector_storage="NanoVectorDBStorage",
            llm_model_func=AsyncMock(return_value=""),
            embedding_func=EmbeddingFunc(
                embedding_dim=8,
                max_token_size=512,
                func=DeterministicEmbedding(),
            ),
        )

    # Serving an empty index over completed source data must refuse.
    refused_rag = make_indexed_rag()
    with pytest.raises(VectorStorageEmptyError):
        await refused_rag.initialize_storages()

    # Offline maintenance opens the stores themselves, rebuilds and flushes
    # them, then permits a fresh serving instance to run the normal gate.
    from ontorag.configuration import ConfigurationManager
    from ontorag.kg.json_kv_impl import JsonKVStorage
    from ontorag.kg.nano_vector_db_impl import NanoVectorDBStorage
    from ontorag.kg.networkx_impl import NetworkXStorage
    from ontorag.namespace import NameSpace

    maintenance = ConfigurationManager(
        tmp_path, workspace, "JsonKVStorage", maintenance=True
    )
    await maintenance.open()
    actual_embedding = EmbeddingFunc(
        embedding_dim=8, max_token_size=512, func=DeterministicEmbedding()
    )
    config = graph_only_rag._build_global_config()
    config["embedding_func"] = actual_embedding
    common = {
        "workspace": workspace,
        "global_config": config,
        "embedding_func": actual_embedding,
    }
    graph = NetworkXStorage(
        namespace=NameSpace.GRAPH_STORE_CHUNK_ENTITY_RELATION, **common
    )
    chunks = JsonKVStorage(namespace=NameSpace.KV_STORE_TEXT_CHUNKS, **common)
    entities_vdb = NanoVectorDBStorage(
        namespace=NameSpace.VECTOR_STORE_ENTITIES,
        meta_fields={"entity_name", "source_id", "content", "file_path"},
        **common,
    )
    relationships_vdb = NanoVectorDBStorage(
        namespace=NameSpace.VECTOR_STORE_RELATIONSHIPS,
        meta_fields={"src_id", "tgt_id", "source_id", "content", "file_path"},
        **common,
    )
    chunks_vdb = NanoVectorDBStorage(
        namespace=NameSpace.VECTOR_STORE_CHUNKS,
        meta_fields={"full_doc_id", "content", "file_path"},
        **common,
    )
    stores = [graph, chunks, entities_vdb, relationships_vdb, chunks_vdb]
    try:
        for store in stores:
            await store.initialize()
        entity_stats = await rebuild_entities_vdb(graph, entities_vdb, config)
        relationship_stats = await rebuild_relationships_vdb(
            graph, relationships_vdb, config
        )
        chunk_stats = await rebuild_chunks_vdb(chunks, chunks_vdb)
    finally:
        for store in reversed(stores):
            await store.finalize()
        await maintenance.close()

    indexed_rag = make_indexed_rag()
    await indexed_rag.initialize_storages()

    entity_ids = [
        compute_mdhash_id("Alice", prefix="ent-"),
        compute_mdhash_id("Bob", prefix="ent-"),
    ]
    relationship_id = compute_mdhash_id("AliceBob", prefix="rel-")
    reopened_docs = await indexed_rag.doc_status.get_docs_by_statuses(
        [DocStatus.PROCESSED]
    )

    assert doc_id in reopened_docs
    assert reopened_docs[doc_id].chunks_list == chunk_ids
    assert entity_stats["rebuilt"] == 2
    assert relationship_stats["rebuilt"] == 1
    assert chunk_stats["rebuilt"] == 1
    assert all(
        record is not None
        for record in await indexed_rag.entities_vdb.get_by_ids(entity_ids)
    )
    assert await indexed_rag.relationships_vdb.get_by_id(relationship_id) is not None
    assert await indexed_rag.chunks_vdb.get_by_id(chunk_ids[0]) is not None

    await indexed_rag.finalize_storages()
