import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ontorag.base import QueryParam
from ontorag.retrieval.graph_expansion import expand_graph
from ontorag.utils import make_relation_chunk_key


def fixture():
    graph = SimpleNamespace(
        node_degrees_batch=AsyncMock(side_effect=lambda names: {n: 2 for n in names}),
        get_nodes_edges_batch=AsyncMock(
            side_effect=lambda names: {
                n: {
                    "A": [("A", "B")],
                    "B": [("A", "B"), ("B", "C")],
                    "C": [("B", "C")],
                }[n]
                for n in names
            }
        ),
    )
    anchors = {
        make_relation_chunk_key("A", "B"): {"chunk_ids": ["c1"]},
        make_relation_chunk_key("B", "C"): {"chunk_ids": ["c2"]},
    }
    tracking = SimpleNamespace(
        get_by_ids=AsyncMock(side_effect=lambda keys: [anchors.get(k) for k in keys])
    )
    chunks = SimpleNamespace(
        get_by_ids=AsyncMock(
            side_effect=lambda ids: [
                {"content": "evidence " + cid, "full_doc_id": "doc"} for cid in ids
            ]
        )
    )
    runtime = SimpleNamespace(
        rag=SimpleNamespace(relation_chunks=tracking),
        filter_chunks=AsyncMock(side_effect=lambda rows, param: rows),
    )
    return graph, chunks, runtime


@pytest.mark.asyncio
async def test_two_hop_walk_has_complete_authoritative_evidence():
    graph, chunks, runtime = fixture()
    paths, rows, report = await expand_graph(
        "evidence c2",
        [{"entity_name": "A"}],
        graph,
        chunks,
        runtime,
        QueryParam(graph_expansion_hops=2),
    )
    assert any(
        p["entities"] == ["A", "B", "C"] and p["chunk_ids"] == ["c1", "c2"]
        for p in paths
    )
    assert {r["chunk_id"] for r in rows} == {"c1", "c2"}
    assert report == {"status": "complete", "calls": 10, "candidates": 2}


@pytest.mark.asyncio
async def test_filtered_evidence_cannot_seed_next_hop():
    graph, chunks, runtime = fixture()
    runtime.filter_chunks = AsyncMock(return_value=[])
    paths, rows, _ = await expand_graph(
        "test",
        [{"entity_name": "A"}],
        graph,
        chunks,
        runtime,
        QueryParam(graph_expansion_hops=2),
    )
    assert paths == rows == []
    assert graph.get_nodes_edges_batch.await_count == 1


@pytest.mark.asyncio
async def test_missing_tracking_never_uses_graph_sources():
    graph, chunks, runtime = fixture()
    runtime.rag.relation_chunks.get_by_ids = AsyncMock(return_value=[None])
    paths, rows, _ = await expand_graph(
        "test",
        [{"entity_name": "A"}],
        graph,
        chunks,
        runtime,
        QueryParam(graph_expansion_hops=2),
    )
    assert paths == rows == []


@pytest.mark.asyncio
async def test_budget_exhaustion_discards_partial_paths():
    graph, chunks, runtime = fixture()
    paths, rows, report = await expand_graph(
        "test",
        [{"entity_name": "A"}],
        graph,
        chunks,
        runtime,
        QueryParam(graph_expansion_hops=2, graph_expansion_max_calls=6),
    )
    assert paths == rows == []
    assert report["calls"] == 6
    assert report["status"] == "budget_exhausted"


@pytest.mark.asyncio
async def test_high_degree_hub_not_fetched():
    graph, chunks, runtime = fixture()
    graph.node_degrees_batch = AsyncMock(return_value={"A": 1000000})
    paths, rows, _ = await expand_graph(
        "test",
        [{"entity_name": "A"}],
        graph,
        chunks,
        runtime,
        QueryParam(graph_expansion_hops=2),
    )
    assert paths == rows == []
    graph.get_nodes_edges_batch.assert_not_called()


@pytest.mark.asyncio
async def test_timeout_fallback_and_external_cancel_propagation():
    graph, chunks, runtime = fixture()
    entered = asyncio.Event()

    async def stall(names):
        entered.set()
        await asyncio.Event().wait()

    graph.node_degrees_batch = stall
    args = ("test", [{"entity_name": "A"}], graph, chunks, runtime)
    paths, rows, report = await expand_graph(
        *args, QueryParam(graph_expansion_hops=1, graph_expansion_timeout=0.01)
    )
    assert paths == rows == []
    assert report["status"] == "budget_exhausted"
    entered.clear()
    task = asyncio.create_task(expand_graph(*args, QueryParam(graph_expansion_hops=1)))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_backend_error_is_not_budget_exhaustion():
    graph, chunks, runtime = fixture()
    chunks.get_by_ids.side_effect = RuntimeError("backend")
    with pytest.raises(RuntimeError, match="backend"):
        await expand_graph(
            "test",
            [{"entity_name": "A"}],
            graph,
            chunks,
            runtime,
            QueryParam(graph_expansion_hops=1),
        )


@pytest.mark.parametrize(
    "options",
    [
        {"graph_expansion_hops": 4},
        {"graph_expansion_hops": True},
        {"graph_expansion_timeout": float("nan")},
        {"graph_expansion_max_calls": 0},
    ],
)
def test_options_reject_unbounded_settings(options):
    with pytest.raises(ValueError):
        QueryParam(**options)


@pytest.mark.asyncio
async def test_context_reports_only_paths_with_retained_support(monkeypatch):
    from ontorag import operate

    graph, chunks, runtime = fixture()
    runtime.attribution = AsyncMock(side_effect=lambda rows, **kw: rows)
    chunks.global_config = {"_retrieval_runtime": runtime}
    monkeypatch.setattr(
        operate,
        "_perform_kg_search",
        AsyncMock(
            return_value={
                "final_entities": [{"entity_name": "A"}],
                "final_relations": [],
                "vector_chunks": [],
                "chunk_tracking": {},
                "query_embedding": None,
            }
        ),
    )
    monkeypatch.setattr(
        operate,
        "_apply_token_truncation",
        AsyncMock(
            return_value={
                "filtered_entities": [],
                "filtered_relations": [],
                "entities_context": "",
                "relations_context": "",
                "entity_id_to_original": {},
                "relation_id_to_original": {},
            }
        ),
    )
    merged = AsyncMock(side_effect=lambda **kw: kw["vector_chunks"])
    monkeypatch.setattr(operate, "_merge_all_chunks", merged)
    # Simulate final token budget retaining c1 only; the two-hop path must vanish.
    monkeypatch.setattr(
        operate,
        "_build_context_str",
        AsyncMock(
            return_value=("evidence", {"data": {"chunks": [{"chunk_id": "c1"}]}})
        ),
    )
    result = await operate._build_query_context(
        "evidence",
        "A",
        "",
        graph,
        None,
        None,
        chunks,
        QueryParam(mode="mix", graph_expansion_hops=2),
    )
    assert {r["chunk_id"] for r in merged.await_args.kwargs["vector_chunks"]} == {
        "c1",
        "c2",
    }
    assert [p["entities"] for p in result.raw_data["data"]["evidence_paths"]] == [
        ["A", "B"]
    ]
    assert result.raw_data["data"]["evidence_paths"][0]["score"] == 0.0


@pytest.mark.asyncio
async def test_backend_timeout_is_not_expansion_deadline():
    graph, chunks, runtime = fixture()
    chunks.get_by_ids.side_effect = TimeoutError("database read timed out")
    with pytest.raises(TimeoutError, match="database"):
        await expand_graph(
            "test",
            [{"entity_name": "A"}],
            graph,
            chunks,
            runtime,
            QueryParam(graph_expansion_hops=1),
        )


@pytest.mark.asyncio
async def test_duplicate_tracking_ids_do_not_expand_path_payload():
    graph, chunks, runtime = fixture()
    runtime.rag.relation_chunks.get_by_ids = AsyncMock(
        return_value=[{"chunk_ids": ["c1"] * 10000}]
    )
    paths, rows, _ = await expand_graph(
        "test",
        [{"entity_name": "A"}],
        graph,
        chunks,
        runtime,
        QueryParam(graph_expansion_hops=1, graph_expansion_max_candidates=2),
    )
    assert paths[0]["edges"][0]["chunk_ids"] == ["c1"]
    assert len(rows) == 1
