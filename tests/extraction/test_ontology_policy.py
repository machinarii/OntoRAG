from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from ontorag.ontology import (
    OntologyPolicy,
    OntologyValidationError,
    validate_extraction,
)
from ontorag.operate import extract_entities, rebuild_knowledge_from_chunks
from tests.extraction.test_mm_entity_image_type import _global_config, _drawing_chunk


def records():
    nodes = {
        name: [{"entity_name": name, "entity_type": kind, "source_id": "chunk"}]
        for name, kind in [("A", "person"), ("B", "company"), ("C", "invalid")]
    }
    edges = {
        pair: [
            {
                "src_id": pair[0],
                "tgt_id": pair[1],
                "keywords": "works for",
                "source_id": "chunk",
            }
        ]
        for pair in [("A", "B"), ("A", "C")]
    }
    return nodes, edges


@pytest.mark.asyncio
async def test_policy_filters_types_relations_and_preserves_provenance():
    nodes, edges = records()
    result = await validate_extraction(
        OntologyPolicy(["person", "company"], [("person", "works for", "company")]),
        "chunk",
        {"content": "test"},
        nodes,
        edges,
    )
    assert set(result[0]) == {"A", "B"}
    assert result[1] == {("A", "B"): edges[("A", "B")]}
    assert "C" in nodes  # callback never mutates caller state


@pytest.mark.asyncio
async def test_multiword_policy_types_and_rule_endpoints_match_extraction_normalization():
    nodes, edges = records()
    nodes["A"][0]["entity_type"] = "researchscientist"
    nodes["B"][0]["entity_type"] = "researchorganization"
    policy = OntologyPolicy(
        ["Research Scientist", "Research Organization"],
        [("Research Scientist", "works for", "Research Organization")],
    )
    kept_nodes, kept_edges = await validate_extraction(
        policy, "chunk", {"content": "A works for B"}, nodes, edges
    )
    assert set(kept_nodes) == {"A", "B"}
    assert kept_edges == {("A", "B"): edges[("A", "B")]}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["raise", "shape", "provenance"])
async def test_broken_validators_fail_closed(kind):
    async def validator(cid, text, nodes, edges):
        if kind == "raise":
            raise RuntimeError("broken")
        if kind == "shape":
            return {"nodes": nodes, "edges": edges}
        nodes["A"][0]["source_id"] = "another-doc"
        return nodes, edges

    with pytest.raises(OntologyValidationError):
        await validate_extraction(validator, "chunk", {"content": "test"}, *records())


@pytest.mark.asyncio
async def test_removing_node_also_removes_its_relations():
    def validator(cid, text, nodes, edges):
        del nodes["C"]
        return nodes, edges

    nodes, edges = await validate_extraction(
        validator, "chunk", {"content": "test"}, *records()
    )
    assert ("A", "C") not in edges


@pytest.mark.asyncio
async def test_multimodal_core_node_survives_empty_valid_extraction():
    config = {**_global_config(), "kg_extraction_validator": OntologyPolicy(["person"])}
    result = await extract_entities(
        _drawing_chunk({"type": "drawing", "id": "d1", "image_type": "Chart"}), config
    )
    nodes, edges = result[0]
    assert set(nodes) == {"d1"}
    assert nodes["d1"][0]["entity_type"] == "chart"
    assert edges == {}


@pytest.mark.asyncio
async def test_empty_valid_extraction_stays_valid():
    config = {**_global_config(), "kg_extraction_validator": OntologyPolicy(["person"])}
    assert await extract_entities(
        {"chunk": {"content": "Acme", "tokens": 4}}, config
    ) == [({}, {})]


@pytest.mark.asyncio
async def test_rebuild_does_not_fallback_to_rejected_semantics():
    config = {**_global_config(), "kg_extraction_validator": OntologyPolicy(["person"])}
    graph = AsyncMock()
    cache = {
        "chunk": [
            ("(entity<|#|>ACME CORP<|#|>ORGANIZATION<|#|>A company)<|COMPLETE|>", 1)
        ]
    }
    with patch(
        "ontorag.operate._get_cached_extraction_results",
        AsyncMock(return_value=(cache, {"chunk": {"content": "Acme"}})),
    ):
        with pytest.raises(OntologyValidationError, match="policy-approved"):
            await rebuild_knowledge_from_chunks(
                {"ACME CORP": ["chunk"]},
                {},
                graph,
                AsyncMock(),
                AsyncMock(),
                AsyncMock(),
                AsyncMock(),
                config,
                rebuild_policy="rollback",
            )
    graph.upsert_node.assert_not_called()
    graph.upsert_edge.assert_not_called()


@asynccontextmanager
async def _uncontended_lock(*args, **kwargs):
    yield


@pytest.mark.asyncio
async def test_accepted_fresh_and_cached_extraction_match_including_multimodal():
    config = {
        **_global_config(),
        "kg_extraction_validator": OntologyPolicy(["organization"]),
    }
    chunks = _drawing_chunk({"type": "drawing", "id": "d1", "image_type": "Chart"})
    chunk_id, chunk = next(iter(chunks.items()))
    fresh_nodes, fresh_edges = (await extract_entities(chunks, config))[0]
    assert set(fresh_nodes) == {"ACME CORP", "d1"}
    assert set(fresh_edges) == {("d1", "ACME CORP")}
    raw_extraction = config["role_llm_funcs"]["extract"].return_value
    cache = {chunk_id: [(raw_extraction, 100)]}
    rebuild_entity = AsyncMock(return_value=False)
    rebuild_relation = AsyncMock(return_value=False)
    with (
        patch(
            "ontorag.operate._get_cached_extraction_results",
            AsyncMock(return_value=(cache, chunks)),
        ),
        patch("ontorag.operate.get_storage_keyed_lock", _uncontended_lock),
        patch("ontorag.operate._rebuild_single_entity", rebuild_entity),
        patch("ontorag.operate._rebuild_single_relationship", rebuild_relation),
    ):
        await rebuild_knowledge_from_chunks(
            {name: [chunk_id] for name in fresh_nodes},
            {pair: [chunk_id] for pair in fresh_edges},
            AsyncMock(),
            AsyncMock(),
            AsyncMock(),
            AsyncMock(),
            AsyncMock(),
            config,
            rebuild_policy="rollback",
        )

    def semantic_records(rows):
        return {
            key: [
                {k: v for k, v in record.items() if k != "timestamp"}
                for record in records
            ]
            for key, records in rows.items()
        }

    replay_nodes = rebuild_entity.await_args.kwargs["chunk_entities"][chunk_id]
    replay_edges = rebuild_relation.await_args.kwargs["chunk_relationships"][chunk_id]
    assert semantic_records(replay_nodes) == semantic_records(fresh_nodes)
    assert semantic_records(replay_edges) == semantic_records(fresh_edges)
    assert replay_nodes["d1"][0]["entity_type"] == "chart"
    assert replay_nodes["d1"][0]["description"] == chunk["content"]
    assert replay_edges[("d1", "ACME CORP")][0]["source_id"] == chunk_id
    assert rebuild_entity.await_count == 2
    assert rebuild_relation.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("async_hook", [False, True])
async def test_throwing_replay_hook_propagates_before_any_storage_mutation(async_hook):
    def broken(*args):
        raise RuntimeError("review policy unavailable")

    validator = AsyncMock(side_effect=broken) if async_hook else broken
    config = {**_global_config(), "kg_extraction_validator": validator}
    graph, entities, relations, chunks, llm_cache = [AsyncMock() for _ in range(5)]
    cache = {"chunk": [(config["role_llm_funcs"]["extract"].return_value, 1)]}
    with patch(
        "ontorag.operate._get_cached_extraction_results",
        AsyncMock(return_value=(cache, {"chunk": {"content": "Acme"}})),
    ):
        with pytest.raises(OntologyValidationError) as exc:
            await rebuild_knowledge_from_chunks(
                {"ACME CORP": ["chunk"]},
                {},
                graph,
                entities,
                relations,
                chunks,
                llm_cache,
                config,
                rebuild_policy="rollback",
            )
    assert isinstance(exc.value.__cause__, RuntimeError)
    for storage in (graph, entities, relations, chunks, llm_cache):
        assert storage.mock_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("rebuild_policy", ["best_effort", "rollback"])
async def test_missing_replay_cache_refuses_before_any_storage_mutation(rebuild_policy):
    config = {
        **_global_config(),
        "kg_extraction_validator": OntologyPolicy(["organization"]),
    }
    graph, entities, relations, chunks, llm_cache = [AsyncMock() for _ in range(5)]
    with patch(
        "ontorag.operate._get_cached_extraction_results",
        AsyncMock(return_value=({}, {"chunk": {"content": "Acme"}})),
    ):
        with pytest.raises(OntologyValidationError, match="missing extraction cache"):
            await rebuild_knowledge_from_chunks(
                {"ACME CORP": ["chunk"]},
                {},
                graph,
                entities,
                relations,
                chunks,
                llm_cache,
                config,
                rebuild_policy=rebuild_policy,
            )
    for storage in (graph, entities, relations, chunks, llm_cache):
        assert storage.mock_calls == []
