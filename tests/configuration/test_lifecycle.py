"""Review regressions for startup/shutdown ordering and baseline evidence."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ontorag.configuration import ConfigurationManager, FileLease
from ontorag.configuration_storage import ConfigurationError
from ontorag.kg.shared_storage import finalize_share_data
from ontorag.tools.rebuild_vdb import RebuildTool, rebuild_chunks_vdb
from tests.configuration.test_startup import make_rag


@pytest.fixture(autouse=True)
def cleanup_shared():
    yield
    finalize_share_data()


async def test_finalize_waits_for_inflight_startup(tmp_path):
    rag = make_rag(tmp_path)
    entered = asyncio.Event()
    proceed = asyncio.Event()
    original_initialize = rag.full_docs.initialize

    async def delayed_initialize():
        entered.set()
        await proceed.wait()
        await original_initialize()

    rag.full_docs.initialize = delayed_initialize
    startup = asyncio.create_task(rag.initialize_storages())
    await entered.wait()
    shutdown = asyncio.create_task(rag.finalize_storages())
    try:
        await asyncio.sleep(0)
        assert not shutdown.done(), (
            "Shutdown released the configuration lease during startup"
        )
    finally:
        proceed.set()
        await startup
        await shutdown
        await rag.finalize_storages()


async def test_cancelled_finalize_closes_remaining_storages_and_configuration(tmp_path):
    rag = make_rag(tmp_path)
    await rag.initialize_storages()
    original_finalize = rag.full_docs.finalize
    rag.full_docs.finalize = AsyncMock(side_effect=asyncio.CancelledError())
    rag.doc_status.finalize = AsyncMock()
    try:
        with pytest.raises(asyncio.CancelledError):
            await rag.finalize_storages()
        assert not rag._configuration_manager.opened
        rag.doc_status.finalize.assert_awaited_once()
        lease = FileLease(tmp_path / ".ontorag_configuration.lock", reuse=False)
        lease.acquire()
        lease.close()
    finally:
        rag.full_docs.finalize = original_finalize
        await rag.finalize_storages()


async def test_runtime_configuration_objects_do_not_leak_into_asdict_config(tmp_path):
    rag = make_rag(tmp_path)
    await rag.initialize_storages()
    try:
        config = rag._build_global_config()
        assert "_configuration_manager" not in config
        assert "configuration_storage" not in config
        assert "_startup_lock" not in config
        assert config["config_storage"] == "JsonKVStorage"
    finally:
        await rag.finalize_storages()


async def test_unnamed_embedding_still_runs_existing_startup_coverage_gate(
    tmp_path, monkeypatch
):
    manager = ConfigurationManager(tmp_path, "review", "JsonKVStorage")
    gate = AsyncMock(
        return_value=SimpleNamespace(source_populated={}, index_empty={}, probes={})
    )
    monkeypatch.setattr("ontorag.vector_space_gate.check_vector_space_at_startup", gate)
    rag = SimpleNamespace(
        embedding_func=SimpleNamespace(model_name=None, embedding_dim=8),
        enable_contextual_embeddings=False,
        entities_vdb=SimpleNamespace(),
        relationships_vdb=SimpleNamespace(),
        chunks_vdb=SimpleNamespace(),
        chunk_entity_relation_graph=SimpleNamespace(),
        text_chunks=SimpleNamespace(),
        doc_status=SimpleNamespace(),
    )
    await manager.open()
    try:
        await manager.establish(rag, ["entities", "relationships", "chunks"])
        gate.assert_awaited_once()
    finally:
        await manager.close()


async def test_boolean_schema_is_corruption_not_a_matching_baseline(tmp_path):
    manager = ConfigurationManager(tmp_path, "review", "JsonKVStorage")
    embedding = SimpleNamespace(model_name="test-model", embedding_dim=8)
    await manager.open()
    try:
        baseline = manager.expected(embedding, "chunks")
        baseline["schema"] = True
        await manager.store.put(manager.key("chunks"), baseline)
        with pytest.raises(ConfigurationError):
            await manager.precheck(embedding)
    finally:
        await manager.close()


async def test_short_chunk_batch_cannot_certify_a_successful_rebuild():
    # A backend that returns fewer rows than requested must not lose omitted
    # IDs through zip() and then stamp a complete embedding baseline.
    class JsonKVStorage:
        _data = {"chunk-1": {}, "chunk-2": {}}
        _storage_lock = asyncio.Lock()
        get_by_ids = AsyncMock(return_value=[])

    vdb = SimpleNamespace(
        drop=AsyncMock(return_value={"status": "success"}),
        upsert=AsyncMock(),
        index_done_callback=AsyncMock(),
    )
    tool = RebuildTool()
    tool.chunks_vdb = vdb
    tool.embedding_func = SimpleNamespace(model_name="new-model", embedding_dim=8)
    tool._configuration_manager = SimpleNamespace(record_rebuilt=AsyncMock())
    # Either strict source reading rejects immediately or certification must
    # reject the incomplete statistics. In both cases no baseline is written.
    with pytest.raises((RuntimeError, ConfigurationError)):
        stats = await rebuild_chunks_vdb(JsonKVStorage(), vdb)
        await tool.record_rebuilt_baselines([stats])
    tool._configuration_manager.record_rebuilt.assert_not_awaited()


async def test_rebuild_cancellation_during_cleanup_releases_maintenance_lease(
    tmp_path, monkeypatch
):
    manager = ConfigurationManager(
        tmp_path, "review", "JsonKVStorage", maintenance=True
    )
    await manager.open()
    entered = asyncio.Event()
    proceed = asyncio.Event()

    async def delayed_finalize():
        entered.set()
        await proceed.wait()

    tool = RebuildTool()
    tool._configuration_manager = manager
    tool.graph = SimpleNamespace(finalize=delayed_finalize)
    tool.setup_storages = AsyncMock(return_value=True)
    tool.confirm_server_stopped = lambda: True
    tool.print_header = lambda: None
    monkeypatch.setattr("builtins.input", lambda *_args: "0")
    running = asyncio.create_task(tool.run())
    try:
        await entered.wait()
        running.cancel()
        proceed.set()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert not manager.opened
        lease = FileLease(tmp_path / ".ontorag_configuration.lock", reuse=False)
        lease.acquire()
        lease.close()
    finally:
        proceed.set()
        await manager.close()
