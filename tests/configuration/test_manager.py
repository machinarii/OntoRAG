"""Configuration identity, baseline, and lease tests without external services."""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ontorag.configuration import ConfigurationManager, FileLease
from ontorag.configuration_storage import ConfigurationError, read_json, write_json
from ontorag.vector_space_gate import StartupEvidence

pytestmark = pytest.mark.offline
TARGETS = ("entities", "relationships", "chunks")


def embedding(model="model-a", dimension=8):
    return SimpleNamespace(model_name=model, embedding_dim=dimension)


@pytest.fixture
async def manager(tmp_path):
    result = ConfigurationManager(tmp_path, "alpha", "JsonKVStorage")
    await result.open()
    try:
        yield result
    finally:
        await result.close()


async def test_identity_survives_reopen(tmp_path):
    first = ConfigurationManager(tmp_path, "alpha", "JsonKVStorage")
    await first.open()
    identity = await first.store.get("$identity")
    anchor = read_json(first.anchor)
    await first.close()
    second = ConfigurationManager(tmp_path, "alpha", "JsonKVStorage")
    await second.open()
    try:
        assert await second.store.get("$identity") == identity
        assert read_json(second.anchor) == anchor
    finally:
        await second.close()


@pytest.mark.parametrize(
    "mutation",
    [
        "identity_missing",
        "identity_changed",
        "uuid_missing",
        "identity_corrupt",
        "anchor_empty",
        "anchor_corrupt",
        "backend_changed",
    ],
)
async def test_identity_damage_refuses_and_releases_leases(tmp_path, mutation):
    first = ConfigurationManager(tmp_path, "alpha", "JsonKVStorage")
    await first.open()
    await first.close()
    rows = read_json(first.store.path)
    anchor = read_json(first.anchor)
    if mutation == "identity_missing":
        rows.pop("$identity")
    elif mutation == "identity_changed":
        rows["$identity"] = {"uuid": "00000000-0000-4000-8000-000000000000"}
    elif mutation == "uuid_missing":
        rows["$identity"] = {}
    elif mutation == "identity_corrupt":
        rows["$identity"] = {"uuid": "not-a-uuid"}
    elif mutation == "anchor_empty":
        anchor = {}
    elif mutation == "anchor_corrupt":
        anchor["uuid"] = "not-a-uuid"
    elif mutation == "backend_changed":
        anchor["backend"] = "PGKVStorage"
    write_json(first.store.path, rows)
    write_json(first.anchor, anchor)
    second = ConfigurationManager(tmp_path, "alpha", "JsonKVStorage")
    with pytest.raises(ConfigurationError):
        await second.open()
    assert not second.opened
    lease = FileLease(tmp_path / ".ontorag_configuration.lock", reuse=False)
    lease.acquire()
    lease.close()


@pytest.mark.parametrize(
    "model,dimension,contextual",
    [
        ("model-b", 8, False),
        ("model-a", 16, False),
        ("model-a", 8, True),
        (None, 8, False),
    ],
)
async def test_precheck_refuses_changed_model_dimension_or_policy(
    manager, model, dimension, contextual
):
    await manager.record_rebuilt(embedding())
    before = await manager.store.all_rows()
    with pytest.raises(ConfigurationError):
        await manager.precheck(embedding(model, dimension), contextual)
    assert await manager.store.all_rows() == before


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"schema": 1},
        {"schema": 1, "model": "model-a", "dimension": 8, "input_policy": "unknown"},
        {
            "schema": 1,
            "model": "model-a",
            "dimension": 8,
            "input_policy": "plain-v1",
            "extra": "bad",
        },
    ],
)
async def test_corrupt_baseline_refuses_instead_of_becoming_missing(manager, value):
    await manager.store.put(manager.key("chunks"), value)
    with pytest.raises(ConfigurationError):
        await manager.precheck(embedding())


async def test_workspace_baselines_are_separate(tmp_path):
    a = ConfigurationManager(tmp_path, "alpha", "JsonKVStorage")
    b = ConfigurationManager(tmp_path, "beta", "JsonKVStorage")
    await a.open()
    await b.open()
    try:
        await a.record_rebuilt(embedding("model-a"))
        assert await b.precheck(embedding("model-b")) == list(TARGETS)
        await b.record_rebuilt(embedding("model-b"), contextual=True)
        assert await a.precheck(embedding("model-a")) == []
        assert await b.precheck(embedding("model-b"), contextual=True) == []
    finally:
        await b.close()
        await a.close()


async def test_unnamed_model_is_allowed_only_without_baseline(manager):
    assert await manager.precheck(embedding(None)) == list(TARGETS)
    with pytest.raises(ConfigurationError, match="model_name"):
        await manager.record_rebuilt(embedding(None))


def rag_stub():
    return SimpleNamespace(
        embedding_func=embedding(),
        enable_contextual_embeddings=False,
        entities_vdb=SimpleNamespace(),
        relationships_vdb=SimpleNamespace(),
        chunks_vdb=SimpleNamespace(get_by_ids=AsyncMock(return_value=[])),
        chunk_entity_relation_graph=SimpleNamespace(),
        doc_status=SimpleNamespace(),
        text_chunks=SimpleNamespace(get_by_ids=AsyncMock(return_value=[])),
    )


@pytest.mark.parametrize(
    "source,index,probe,records",
    [
        (False, True, None, True),
        (False, None, None, False),
        (None, True, None, False),
        (False, False, None, False),
        (True, False, True, True),
        (True, False, None, False),
    ],
)
async def test_adoption_requires_positive_per_target_evidence(
    manager, monkeypatch, source, index, probe, records
):
    evidence = StartupEvidence(
        source_populated={"entities": source},
        index_empty={"entities": index},
        probes={"entities": probe},
    )
    monkeypatch.setattr(
        "ontorag.vector_space_gate.check_vector_space_at_startup",
        AsyncMock(return_value=evidence),
    )
    await manager.establish(rag_stub(), ["entities", "relationships"])
    assert (await manager.store.get(manager.key("entities")) is not None) is records
    assert await manager.store.get(manager.key("relationships")) is None


async def test_missing_chunk_policy_evidence_does_not_record_baseline(
    manager, monkeypatch
):
    evidence = StartupEvidence(probes={"chunks": True})
    monkeypatch.setattr(
        "ontorag.vector_space_gate.check_vector_space_at_startup",
        AsyncMock(return_value=evidence),
    )
    monkeypatch.setattr(
        "ontorag.vector_space_gate._sample_chunk_ids", AsyncMock(return_value=[])
    )
    await manager.establish(rag_stub(), ["chunks"])
    assert await manager.store.get(manager.key("chunks")) is None


async def test_chunk_policy_mismatch_refuses(manager, monkeypatch):
    monkeypatch.setattr(
        "ontorag.vector_space_gate._sample_chunk_ids",
        AsyncMock(return_value=["chunk-1"]),
    )
    rag = rag_stub()
    rag.chunks_vdb.get_by_ids.return_value = [
        {"id": "chunk-1", "content": "enriched body"}
    ]
    rag.text_chunks.get_by_ids.return_value = [{"content": "body"}]
    with pytest.raises(ConfigurationError, match="input policy"):
        await manager._check_chunk_policy(rag)


_CHILD = """
import asyncio, sys
from ontorag.configuration import ConfigurationManager, FileLease
from ontorag.configuration_storage import ConfigurationError
async def run():
    manager = ConfigurationManager(sys.argv[1], sys.argv[2], "JsonKVStorage")
    try:
        await manager.open()
    except ConfigurationError:
        sys.exit(23)
    await manager.close()
asyncio.run(run())
"""


def child_open(path, workspace):
    return subprocess.run(
        [sys.executable, "-c", _CHILD, str(path), workspace],
        cwd=Path(__file__).resolve().parents[2],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


async def test_json_workspace_lock_blocks_other_process_but_not_other_workspace(
    manager,
):
    assert child_open(manager.working_dir, "alpha").returncode == 23
    assert child_open(manager.working_dir, "beta").returncode == 0
    await manager.close()
    assert child_open(manager.working_dir, "alpha").returncode == 0


async def test_same_process_shared_lease_survives_first_close(manager):
    second = ConfigurationManager(manager.working_dir, "alpha", "JsonKVStorage")
    await second.open()
    await manager.close()
    await manager.close()
    try:
        assert child_open(manager.working_dir, "alpha").returncode == 23
    finally:
        await second.close()
    assert child_open(manager.working_dir, "alpha").returncode == 0


def test_lease_double_acquire_and_close_releases_lock(tmp_path):
    lease = FileLease(tmp_path / "lease")
    lease.acquire()
    lease.acquire()
    lease.close()
    other = FileLease(tmp_path / "lease", reuse=False)
    other.acquire()
    other.close()


@pytest.mark.parametrize(
    "field,value", [("schema", True), ("dimension", 8.0), ("dimension", True)]
)
async def test_baseline_numeric_types_are_not_coerced(manager, field, value):
    record = manager.expected(embedding(), "chunks")
    record[field] = value
    await manager.store.put(manager.key("chunks"), record)
    with pytest.raises(ConfigurationError):
        await manager.precheck(embedding())


async def test_named_empty_workspace_records_baselines_before_model_change(tmp_path):
    import numpy as np
    from ontorag import OntoRAG
    from ontorag.utils import EmbeddingFunc, Tokenizer, TokenizerInterface

    class Characters(TokenizerInterface):
        def encode(self, content):
            return [ord(c) for c in content]

        def decode(self, tokens):
            return "".join(chr(t) for t in tokens)

    async def embed(texts, **kwargs):
        return np.ones((len(texts), 8))

    def make_rag(model):
        return OntoRAG(
            working_dir=str(tmp_path),
            workspace="alpha",
            llm_model_func=AsyncMock(return_value=""),
            embedding_func=EmbeddingFunc(embedding_dim=8, func=embed, model_name=model),
            tokenizer=Tokenizer("characters", Characters()),
        )

    first = make_rag("model-a")
    await first.initialize_storages()
    try:
        manager = first._configuration_manager
        for target in TARGETS:
            assert await manager.store.get(manager.key(target)) == manager.expected(
                first.embedding_func, target
            )
    finally:
        await first.finalize_storages()
    second = make_rag("model-b")
    second._initialize_business_storages = AsyncMock()
    with pytest.raises(ConfigurationError, match="baseline mismatch"):
        await second.initialize_storages()
    second._initialize_business_storages.assert_not_awaited()


async def test_chunk_policy_checks_beyond_first_three_records(manager, monkeypatch):
    ids = [f"chunk-{i}" for i in range(4)]

    async def sample(_store, limit):
        return ids[:limit]

    monkeypatch.setattr("ontorag.vector_space_gate._sample_chunk_ids", sample)
    rag = rag_stub()
    rag.text_chunks.get_by_ids.side_effect = lambda keys: [
        {"content": "body"} for _ in keys
    ]
    rag.chunks_vdb.get_by_ids.side_effect = lambda keys: [
        {"id": key, "content": "enriched body" if key == ids[-1] else "body"}
        for key in keys
    ]
    with pytest.raises(ConfigurationError, match="input policy"):
        await manager._check_chunk_policy(rag)
