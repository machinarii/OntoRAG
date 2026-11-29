"""Real file-backend startup ordering, with deterministic offline embeddings."""

from unittest.mock import AsyncMock

import numpy as np
import pytest

from ontorag import OntoRAG
from ontorag.configuration_storage import ConfigurationError
from ontorag.kg.shared_storage import finalize_share_data
from ontorag.utils import EmbeddingFunc, Tokenizer, TokenizerInterface


class Chars(TokenizerInterface):
    def encode(self, text):
        return list(text.encode())

    def decode(self, tokens):
        return bytes(tokens).decode()


async def embed(texts, **kwargs):
    return np.ones((len(texts), 8))


def make_rag(path, model="test-model", **kwargs):
    return OntoRAG(
        working_dir=str(path),
        workspace="test",
        llm_model_func=AsyncMock(return_value="answer"),
        tokenizer=Tokenizer("chars", Chars()),
        embedding_func=EmbeddingFunc(
            embedding_dim=8, max_token_size=1000, model_name=model, func=embed
        ),
        **kwargs,
    )


@pytest.fixture(autouse=True)
def cleanup_shared():
    yield
    finalize_share_data()


async def test_new_workspace_records_all_baselines_then_refuses_model_before_vectors(
    tmp_path,
):
    rag = make_rag(tmp_path)
    await rag.initialize_storages()
    manager = rag._configuration_manager
    for target in ("entities", "relationships", "chunks"):
        assert await manager.store.get(manager.key(target)) == manager.expected(
            rag.embedding_func, target
        )
    await rag.finalize_storages()
    changed = make_rag(tmp_path, model="different-model")
    changed.entities_vdb.initialize = AsyncMock()
    with pytest.raises(ConfigurationError, match="baseline mismatch"):
        await changed.initialize_storages()
    changed.entities_vdb.initialize.assert_not_awaited()
    with pytest.raises(ConfigurationError, match="baseline mismatch"):
        await changed.initialize_storages()
    await changed.finalize_storages()


async def test_contextual_policy_change_refuses_without_mutation(tmp_path):
    rag = make_rag(tmp_path)
    await rag.initialize_storages()
    await rag.finalize_storages()
    changed = make_rag(tmp_path, enable_contextual_embeddings=True)
    with pytest.raises(ConfigurationError, match="chunks"):
        await changed.initialize_storages()
    await changed.finalize_storages()


async def test_partial_initialization_failure_releases_configuration(tmp_path):
    rag = make_rag(tmp_path)
    rag.text_chunks.initialize = AsyncMock(
        side_effect=RuntimeError("synthetic init failure")
    )
    rag.full_docs.finalize = AsyncMock()
    with pytest.raises(RuntimeError, match="synthetic init failure"):
        await rag.initialize_storages()
    rag.full_docs.finalize.assert_awaited_once()
    assert not rag._configuration_manager.opened
    with pytest.raises(RuntimeError, match="synthetic init failure"):
        await rag.initialize_storages()
    await rag.finalize_storages()
