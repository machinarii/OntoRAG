"""Agent ontology lifecycle and integration, using only synthetic source chunks."""

import asyncio
import copy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ontorag.custom_ontology import (
    OntologyClass,
    OntologyConflictError,
    OntologyEvidence,
    OntologyRegistry,
    OntologyRelation,
)
from ontorag.ontology import validate_extraction

SENSOR = OntologyClass(
    "urn:ontorag:sensor",
    "Sensor",
    "A device that measures a quantity.",
    aliases=("Detector",),
)
THERMAL = OntologyClass(
    "urn:ontorag:thermal",
    "Thermal sensor",
    "A sensor for temperature.",
    parents=(SENSOR.iri,),
)
TEMP = OntologyClass(
    "urn:ontorag:temperature", "Temperature", "A measured thermal quantity."
)
MEASURES = OntologyRelation(
    "urn:ontorag:measures",
    "measures",
    "A sensor measures a quantity.",
    SENSOR.iri,
    TEMP.iri,
    aliases=("observes",),
)
QUOTE = "A thermal sensor measures temperature."


def registry(tmp_path, workspace="lab"):
    return OntologyRegistry(tmp_path / "ontology.sqlite", workspace=workspace)


def sources(workspace="lab", content=QUOTE):
    return SimpleNamespace(
        workspace=workspace, get_by_ids=AsyncMock(return_value=[{"content": content}])
    )


def propose(store, classes=(SENSOR, THERMAL, TEMP), relations=(MEASURES,), **kw):
    return store.propose(
        agent_id="author",
        classes=classes,
        relations=relations,
        evidence=[OntologyEvidence("chunk-1", QUOTE)],
        rationale="Missing sensor domain.",
        expected_revision=kw.pop("expected_revision", store.inspect()["revision"]),
        **kw,
    )


async def accept(store, proposal, **kw):
    return await store.review(
        proposal,
        agent_id="reviewer",
        decision="accept",
        rationale="Checked definitions, hierarchy and cited evidence.",
        chunk_storage=kw.pop("chunk_storage", sources()),
        **kw,
    )


@pytest.mark.asyncio
async def test_pending_is_invisible_and_acceptance_is_durable(tmp_path):
    store = registry(tmp_path)
    before = store.snapshot()
    pid = propose(store)
    assert store.snapshot().export() == {"classes": [], "relations": []}
    assert store.snapshot().term_coverage(["Sensor"])["unmapped"] == ["Sensor"]
    sid = await accept(store, pid)
    restarted = registry(tmp_path)
    assert restarted.snapshot().snapshot_id == sid
    assert restarted.snapshot().term_coverage(
        ["Detector", "THERMAL SENSOR", "missing"]
    )["mapped"] == {"Detector": SENSOR.iri, "THERMAL SENSOR": THERMAL.iri}
    assert before.export() == {"classes": [], "relations": []}
    review = restarted.inspect()["proposals"][pid]
    assert review["reviewer"] == "reviewer"
    assert review["evidence_hashes"]["chunk-1"]
    detached = restarted.snapshot().export()
    detached["classes"].clear()
    assert restarted.snapshot().export()["classes"]


@pytest.mark.asyncio
async def test_self_review_and_repeated_review_are_refused(tmp_path):
    store = registry(tmp_path)
    pid = propose(store)
    with pytest.raises(ValueError, match="different agent"):
        await store.review(
            pid,
            agent_id="author",
            decision="accept",
            rationale="ok",
            chunk_storage=sources(),
        )
    await accept(store, pid)
    with pytest.raises(ValueError, match="already been reviewed"):
        await accept(store, pid)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "storage",
    [
        None,
        sources("other"),
        sources(content="Different text."),
        SimpleNamespace(workspace="lab", get_by_ids=AsyncMock(return_value=[None])),
        SimpleNamespace(workspace="lab", get_by_ids=AsyncMock(return_value=[])),
    ],
)
async def test_missing_wrong_workspace_or_changed_evidence_cannot_publish(
    tmp_path, storage
):
    store = registry(tmp_path)
    pid = propose(store)
    with pytest.raises(ValueError):
        await accept(store, pid, chunk_storage=storage)
    assert store.inspect()["revision"] == 0
    assert store.inspect()["proposals"][pid]["status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [RuntimeError("storage unavailable"), asyncio.CancelledError()]
)
async def test_read_failure_and_cancellation_do_not_change_proposal(tmp_path, error):
    store = registry(tmp_path)
    pid = propose(store)
    storage = sources()
    storage.get_by_ids.side_effect = error
    with pytest.raises(type(error)):
        await accept(store, pid, chunk_storage=storage)
    assert store.inspect()["proposals"][pid]["status"] == "pending"


@pytest.mark.asyncio
async def test_rejection_does_not_publish(tmp_path):
    store = registry(tmp_path)
    pid = propose(store)
    assert (
        await store.review(
            pid, agent_id="reviewer", decision="reject", rationale="Not supported"
        )
        is None
    )
    assert store.inspect()["revision"] == 0
    assert store.snapshot().export()["classes"] == []
    assert store.inspect()["proposals"][pid]["status"] == "rejected"


@pytest.mark.asyncio
async def test_stale_proposal_and_rollback(tmp_path):
    store = registry(tmp_path)
    empty = store.snapshot().snapshot_id
    first = propose(store)
    second = propose(
        store, classes=(replace(SENSOR, iri="urn:ontorag:other"),), relations=()
    )
    active = await accept(store, first)
    with pytest.raises(OntologyConflictError):
        await accept(store, second)
    assert store.snapshot().snapshot_id == active
    store.activate_snapshot(
        empty, agent_id="reviewer", rationale="Revert release", expected_revision=1
    )
    assert store.snapshot().export()["classes"] == []
    with pytest.raises(OntologyConflictError):
        propose(store, expected_revision=0)
    store.activate_snapshot(
        active, agent_id="reviewer", rationale="Restore", expected_revision=2
    )
    assert store.snapshot().snapshot_id == active
    with pytest.raises(OntologyConflictError):
        store.activate_snapshot(
            empty, agent_id="reviewer", rationale="stale", expected_revision=2
        )


@pytest.mark.asyncio
async def test_concurrent_review_keeps_one_release(tmp_path):
    store = registry(tmp_path)
    first = propose(store)
    second = propose(
        store, classes=(replace(SENSOR, iri="urn:ontorag:other"),), relations=()
    )
    started, resume = asyncio.Event(), asyncio.Event()

    async def delayed(ids):
        started.set()
        await resume.wait()
        return [{"content": QUOTE}]

    storage = SimpleNamespace(workspace="lab", get_by_ids=delayed)
    task = asyncio.create_task(accept(store, first, chunk_storage=storage))
    await started.wait()
    sid = await accept(registry(tmp_path), second)
    resume.set()
    with pytest.raises(OntologyConflictError):
        await task
    assert store.snapshot().snapshot_id == sid
    assert store.inspect()["proposals"][first]["status"] == "pending"


@pytest.mark.parametrize(
    "classes,relations,error",
    [
        ((SENSOR, replace(THERMAL, parents=("unknown",))), (), "Unknown parent"),
        ((replace(SENSOR, parents=(THERMAL.iri,)), THERMAL), (), "cycle"),
        ((SENSOR, replace(THERMAL, scope="document")), (), "same scope"),
        ((SENSOR, replace(TEMP, aliases=("det ector",))), (), "Ambiguous"),
        ((SENSOR, SENSOR), (), "Duplicate"),
        ((SENSOR,), (MEASURES,), "domain/range"),
        ((replace(SENSOR, iri="http://yago/custom"),), (), "urn:ontorag"),
    ],
)
def test_invalid_schemas_fail_atomically(tmp_path, classes, relations, error):
    store = registry(tmp_path)
    with pytest.raises(ValueError, match=error):
        propose(store, classes=classes, relations=relations)
    assert store.inspect()["proposals"] == {}


def test_workspace_isolation_and_base_cannot_be_overwritten(tmp_path):
    base = OntologyClass("http://yago/Device", "Device", "A device")
    store = OntologyRegistry(
        tmp_path / "ontology.sqlite", workspace="lab", base_classes=(base,)
    )
    assert store.snapshot().term_coverage(["device"])["mapped"]["device"] == base.iri
    assert registry(tmp_path, "different").snapshot().export()["classes"] == []
    with pytest.raises(ValueError, match="cannot be replaced"):
        OntologyRegistry(
            tmp_path / "ontology.sqlite",
            workspace="lab",
            base_classes=(replace(base, description="changed"),),
        )
    with pytest.raises(ValueError, match="replaced or reused"):
        propose(store, classes=(base,), relations=())


@pytest.mark.asyncio
async def test_inherited_rules_filter_without_rewriting_provenance(tmp_path):
    store = registry(tmp_path)
    await accept(store, propose(store))
    snapshot = store.snapshot()
    nodes = {
        "S": [{"entity_type": "Thermalsensor", "source_id": "chunk-1"}],
        "T": [{"entity_type": "Temperature", "source_id": "chunk-1"}],
        "X": [{"entity_type": "Unknown", "source_id": "chunk-1"}],
    }
    edges = {
        ("S", "T"): [
            {"keywords": "observes", "source_id": "chunk-1", "description": "fact"}
        ],
        ("T", "S"): [{"keywords": "observes", "source_id": "chunk-1"}],
        ("S", "X"): [{"keywords": "measures", "source_id": "chunk-1"}],
    }
    original = copy.deepcopy((nodes, edges))
    kept, relations = await validate_extraction(
        snapshot.extraction_policy(), "chunk-1", {"content": QUOTE}, nodes, edges
    )
    assert set(kept) == {"S", "T"}
    assert relations == {("S", "T"): edges[("S", "T")]}
    assert (nodes, edges) == original
    assert "Thermal sensor" in snapshot.extraction_guidance()


@pytest.mark.asyncio
async def test_document_classes_and_multiple_inheritance(tmp_path):
    store = registry(tmp_path)
    parent = OntologyClass(
        "urn:ontorag:manual", "Manual", "Instruction document", scope="document"
    )
    other = OntologyClass(
        "urn:ontorag:technical",
        "Technical document",
        "Engineering document",
        scope="document",
    )
    child = OntologyClass(
        "urn:ontorag:sensor-manual",
        "Sensor manual",
        "Sensor instructions",
        scope="document",
        parents=(parent.iri, other.iri),
    )
    await accept(store, propose(store, classes=(parent, other, child), relations=()))
    exported = {c.iri: c for c in store.snapshot().document_classes()}
    assert exported[child.iri].parent_iris == [parent.iri, other.iri]
    assert store.snapshot().term_coverage(["Sensor manual"])["unmapped"] == [
        "Sensor manual"
    ]
    assert store.snapshot().term_coverage(["Sensor manual"], scope="document")["mapped"]


def test_empty_evidence_and_invalid_definitions(tmp_path):
    store = registry(tmp_path)
    with pytest.raises(ValueError, match="evidence"):
        store.propose(
            agent_id="a",
            classes=(SENSOR,),
            evidence=[],
            rationale="reason",
            expected_revision=0,
        )
    with pytest.raises(ValueError):
        OntologyClass("id", "", "description")
    with pytest.raises(ValueError):
        replace(MEASURES, symmetric="false")


@pytest.mark.asyncio
async def test_custom_taxonomy_keeps_its_own_source_attribution(tmp_path):
    from ontorag.taxonomy.graph_loader import load_taxonomy_to_graph
    from ontorag.taxonomy.class_index import build_class_index

    store = registry(tmp_path)
    parent = OntologyClass(
        "urn:ontorag:manual", "Manual", "Instructions", scope="document"
    )
    child = OntologyClass(
        "urn:ontorag:guide",
        "Guide",
        "A practical manual",
        scope="document",
        parents=(parent.iri,),
    )
    await accept(store, propose(store, classes=(parent, child), relations=()))
    snapshot = store.snapshot()
    graph = SimpleNamespace(
        upsert_node=AsyncMock(),
        upsert_edge=AsyncMock(),
        index_done_callback=AsyncMock(),
    )
    provenance = "ontology:" + snapshot.snapshot_id
    await load_taxonomy_to_graph(
        snapshot.document_classes(), graph, source_id=provenance
    )
    rows = {c.args[0]: c.args[1] for c in graph.upsert_node.await_args_list}
    assert rows[child.iri]["source_id"] == provenance
    assert graph.upsert_edge.await_args.args[2]["source_id"] == provenance
    graph.get_node = AsyncMock(side_effect=lambda iri: rows.get(iri))
    vectors = SimpleNamespace(upsert=AsyncMock(), index_done_callback=AsyncMock())
    await build_class_index(list(rows), graph, vectors)
    assert vectors.upsert.await_args.args[0][child.iri]["iri"] == child.iri
    with pytest.raises(ValueError, match="entity class"):
        snapshot.extraction_policy()


@pytest.mark.asyncio
async def test_symmetric_rules_and_real_extraction_entrypoint(tmp_path):
    from ontorag.operate import extract_entities
    from tests.extraction.test_mm_entity_image_type import _global_config

    store = registry(tmp_path)
    await accept(store, propose(store, relations=(replace(MEASURES, symmetric=True),)))
    snapshot = store.snapshot()
    config = _global_config()
    reply = (
        "entity<|#|>SENSOR A<|#|>Thermal sensor<|#|>Measures temperature.\n"
        "entity<|#|>TEMP<|#|>Temperature<|#|>Thermal measurement.\n"
        "relation<|#|>TEMP<|#|>SENSOR A<|#|>measures<|#|>Temperature measured by sensor A.\n"
        "<|COMPLETE|>"
    )
    config["role_llm_funcs"]["extract"].return_value = reply
    config["kg_extraction_validator"] = snapshot.extraction_policy()
    config["addon_params"] = {"entity_types_guidance": snapshot.extraction_guidance()}
    result = await extract_entities(
        {"chunk-1": {"content": QUOTE, "tokens": 20}}, config
    )
    nodes, edges = result[0]
    assert set(nodes) == {"SENSOR A", "TEMP"}
    assert len(edges) == 1
    assert next(iter(edges.values()))[0]["source_id"] == "chunk-1"
    assert (
        MEASURES.iri
        in snapshot.term_coverage(["measures"], scope="relation")["mapped"].values()
    )


@pytest.mark.asyncio
async def test_rollback_does_not_release_published_identifiers(tmp_path):
    store = registry(tmp_path)
    empty = store.snapshot().snapshot_id
    await accept(store, propose(store))
    store.activate_snapshot(
        empty, agent_id="reviewer", rationale="rollback", expected_revision=1
    )
    with pytest.raises(ValueError, match="replaced or reused"):
        propose(
            store,
            classes=(replace(SENSOR, description="A different meaning"),),
            relations=(),
        )


@pytest.mark.asyncio
async def test_two_reviewers_cannot_finalize_same_proposal(tmp_path):
    store = registry(tmp_path)
    pid = propose(store)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def delayed(ids):
        entered.set()
        await resume.wait()
        return [{"content": QUOTE}]

    task = asyncio.create_task(
        accept(
            store,
            pid,
            chunk_storage=SimpleNamespace(workspace="lab", get_by_ids=delayed),
        )
    )
    await entered.wait()
    await store.review(
        pid,
        agent_id="other-reviewer",
        decision="reject",
        rationale="Rejected during evidence read",
    )
    resume.set()
    with pytest.raises(OntologyConflictError):
        await task
    assert store.inspect()["proposals"][pid]["status"] == "rejected"
    assert store.inspect()["revision"] == 0
