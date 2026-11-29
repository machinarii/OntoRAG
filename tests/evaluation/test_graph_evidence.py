"""Label semantics and real HTTP contract; no live services or synthetic ranker."""

import copy
import json
from pathlib import Path

import httpx
import pytest

from ontorag.evaluation.evidence_metrics import (
    evidence_metrics,
    human_metrics,
    measured_cost,
)
from ontorag.evaluation.retrieval_benchmark import (
    apply_annotations,
    default_profiles,
    evaluate_cases,
    summarize,
    validate_cases,
)

FIXTURE = Path(__file__).parents[2] / "ontorag/evaluation/graph_evidence_cases.json"


def path_fixture():
    case = {
        "query": "What inspection does the pump require?",
        "expected_chunk_ids": ["pump", "controller"],
        "expected_paths": [
            {
                "nodes": ["PUMP", "CONTROLLER", "INSPECTION"],
                "supporting_chunk_ids": ["pump", "controller"],
            }
        ],
    }
    chunks = [{"chunk_id": c} for c in ["pump", "controller", "distractor"]]
    edges = [
        {"src_id": "PUMP", "tgt_id": "CONTROLLER", "chunk_ids": ["pump"]},
        {"src_id": "CONTROLLER", "tgt_id": "INSPECTION", "chunk_ids": ["controller"]},
    ]
    paths = [
        {
            "entities": ["PUMP", "CONTROLLER", "INSPECTION"],
            "edges": edges,
            "chunk_ids": ["pump", "controller"],
        }
    ]
    return case, chunks, edges, paths


def test_path_requires_all_hops_and_retained_evidence():
    case, chunks, edges, paths = path_fixture()
    full = evidence_metrics(chunks, edges, case, 10, paths)
    assert full["evidence_recall"] == 1
    assert full["evidence_precision"] == pytest.approx(2 / 3)
    assert full["supporting_evidence_completeness"] is True
    assert full["supporting_path_completeness"] == 1
    assert (
        evidence_metrics(chunks, edges, case, 1, paths)["supporting_path_completeness"]
        == 0
    )
    paths[0]["edges"] = edges[:1]
    incomplete = evidence_metrics(chunks, edges, case, 10, paths)
    assert incomplete["path_structure_completeness"] == 1
    assert incomplete["supporting_path_completeness"] == 0


def test_edges_without_explicit_paths_do_not_fabricate_support():
    case, chunks, edges, _ = path_fixture()
    metrics = evidence_metrics(chunks, edges, case, 10)
    assert metrics["path_structure_completeness"] == 1
    assert metrics["supporting_path_completeness"] == 0
    assert (
        evidence_metrics(chunks, edges[:1], case, 10)["path_structure_completeness"]
        == 0
    )


def test_edge_source_must_survive_context_selection():
    case, chunks, edges, paths = path_fixture()
    paths[0]["edges"][1]["chunk_ids"] = ["pruned"]
    assert (
        evidence_metrics(chunks, edges, case, 10, paths)["supporting_path_completeness"]
        == 0
    )


def test_file_granularity_deduplicates_and_accepts_reversed_undirected_paths():
    case, chunks, edges, paths = path_fixture()
    case["expected_files"] = case.pop("expected_chunk_ids")
    case["expected_paths"][0]["supporting_files"] = case["expected_paths"][0].pop(
        "supporting_chunk_ids"
    )
    for chunk in chunks:
        chunk["file_path"] = chunk["chunk_id"]
    chunks.insert(1, {"chunk_id": "pump-copy", "file_path": "pump"})
    paths[0]["entities"].reverse()
    metrics = evidence_metrics(chunks, edges, case, 2, paths)
    assert metrics["evidence_unit"] == "file_path"
    assert metrics["evidence_precision"] == 1
    assert metrics["supporting_path_completeness"] == 1


def test_empty_gold_is_not_perfect_recall_or_inferred_abstention():
    metrics = evidence_metrics(
        [{"file_path": "irrelevant"}], [], {"expected_files": []}, 10
    )
    assert metrics["evidence_precision"] == 0
    assert metrics["evidence_recall"] is None
    assert metrics["supporting_evidence_completeness"] is None
    human = human_metrics(
        "The retrieved sources conflict", [], None, {"unanswerable": True}
    )
    assert human["abstained"] is None
    assert human["answered_unanswerable"] is None


def test_human_support_and_abstention_are_explicit_and_reference_bound():
    text = "Inspection is every 90 days [1]."
    refs = [
        {
            "reference_id": "1",
            "file_path": "controller.md",
            "content": ["Every 90 days."],
        }
    ]
    baseline = human_metrics(text, refs, None, {})
    annotation = {
        "response_sha256": baseline["response_sha256"],
        "citation_support": [
            {"claim": "90 days", "reference_id": "1", "supported": True},
            {"claim": "unrelated claim", "reference_id": "1", "supported": False},
        ],
        "abstained": False,
        "answer_correct": False,
    }
    metrics = human_metrics(text, refs, annotation, {"expected_abstention": False})
    assert metrics["citation_support"] == 0.5
    assert metrics["human_labelled_citations"] == 2
    assert metrics["abstention_correct"] is True
    assert metrics["human_answer_correct"] is False
    with pytest.raises(ValueError, match="SHA256"):
        human_metrics(text + " Changed", refs, annotation, {})
    with pytest.raises(ValueError, match="SHA256"):
        human_metrics(
            text, [{"reference_id": "1", "file_path": "wrong"}], annotation, {}
        )
    annotation["citation_support"][0]["reference_id"] = "missing"
    with pytest.raises(ValueError, match="claim/reference"):
        human_metrics(text, refs, annotation, {})


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), True, "0.1"])
def test_bad_cost_meter_is_rejected(value):
    with pytest.raises(ValueError, match="cost_usd"):
        measured_cost({"cost_usd": value})


def test_meter_absence_is_unknown_and_zero_is_a_valid_measurement():
    assert measured_cost({}) is None
    assert measured_cost({"cost_usd": 0}) == 0
    assert measured_cost({"metadata": {"cost_usd": 0.25}}) == 0.25


def test_summary_reports_latency_nearest_rank_and_partial_label_coverage():
    rows = [
        {"retrieval_seconds": n, "answer_seconds": n + 1, "cost_usd": 0.1}
        for n in range(1, 21)
    ]
    rows[0].update(citation_support=1, human_labelled_citations=1, abstained=False)
    report = summarize(rows)
    assert report["p95_retrieval_seconds"] == 19
    assert report["p95_answer_seconds"] == 20
    assert report["total_cost_usd"] == pytest.approx(2)
    assert report["scored_cases"]["citation_support"] == 1
    assert report["human_labelled_abstentions"] == 1
    rows[0]["cost_usd"] = None
    report = summarize(rows)
    assert report["total_cost_usd"] is None
    assert report["fully_metered_cases"] == 19
    assert summarize([])["p95_retrieval_seconds"] is None


def test_default_profiles_control_one_variable_per_ablation():
    profiles = default_profiles()
    assert {
        profiles[mode]["mode"] for mode in ["naive", "local", "global", "hybrid", "mix"]
    } == {"naive", "local", "global", "hybrid", "mix"}
    for name in profiles:
        if name.startswith("mix_"):
            changed = {
                key
                for key in profiles[name]
                if profiles[name][key] != profiles["mix"][key]
            }
            assert len(changed) == 1


async def test_api_answer_review_is_offline_and_cost_includes_both_requests():
    requests = []
    case = {
        "id": "unsupported",
        "query": "What is the serial number?",
        "expected_files": [],
        "unanswerable": True,
        "options": {"enable_rerank": True},
    }

    def handle(request):
        requests.append(json.loads(request.content))
        if request.url.path == "/query/data":
            return httpx.Response(
                200,
                json={
                    "status": "failure",
                    "metadata": {"failure_reason": "no_results", "cost_usd": 0.01},
                    "data": {},
                },
            )
        return httpx.Response(
            200,
            json={
                "response": "There is no serial number in the supplied evidence.",
                "references": [],
                "llm_generated": False,
                "cost_usd": 0.02,
            },
        )

    async with httpx.AsyncClient(
        base_url="http://test/", transport=httpx.MockTransport(handle)
    ) as client:
        rows = await evaluate_cases(
            client, [case], {"enable_rerank": False}, answers=True
        )
    row = rows[0]
    assert row["cost_usd"] == pytest.approx(0.03)
    assert row["abstained"] is None  # llm_generated is not a human abstention label.
    assert all(request["enable_rerank"] is False for request in requests)
    assert requests[1]["include_chunk_content"] is True
    labels = {
        "mix": {
            "unsupported": {
                "response_sha256": row["response_sha256"],
                "abstained": True,
            }
        }
    }
    saved = {"profiles": {"mix": {"cases": rows}}}
    apply_annotations(saved, [case], labels)
    assert saved["profiles"]["mix"]["summary"]["abstention_correct"] == 1
    assert row["answered_unanswerable"] is False
    assert len(requests) == 2


async def test_unknown_answer_cost_does_not_erase_retrieval_meter_or_invent_total():
    def handle(request):
        if request.url.path == "/query/data":
            return httpx.Response(
                200, json={"status": "success", "data": {}, "cost_usd": 0.01}
            )
        return httpx.Response(200, json={"response": "Unknown", "references": []})

    async with httpx.AsyncClient(
        base_url="http://test/", transport=httpx.MockTransport(handle)
    ) as client:
        rows = await evaluate_cases(
            client,
            [{"query": "What is unknown?", "expected_files": []}],
            {},
            answers=True,
        )
    assert rows[0]["retrieval_cost_usd"] == 0.01
    assert rows[0]["cost_usd"] is None


@pytest.mark.parametrize(
    "category",
    [
        "two_hop",
        "contradictory_revision",
        "unsupported",
        "taxonomy_filtering",
        "visual_grounding",
    ],
)
async def test_synthetic_case_contracts_and_missing_evidence_detection(category):
    dataset = json.loads(FIXTURE.read_text())
    validate_cases(dataset["cases"])
    case = next(case for case in dataset["cases"] if case["category"] == category)
    chunks = [
        {"chunk_id": f"chunk-{i}", "file_path": path, "content": "synthetic evidence"}
        for i, path in enumerate(case["expected_files"])
    ]

    def handle(request):
        assert json.loads(request.content)["query"] == case["query"]
        return httpx.Response(
            200, json={"status": "success", "data": {"chunks": chunks}}
        )

    async with httpx.AsyncClient(
        base_url="http://test/", transport=httpx.MockTransport(handle)
    ) as client:
        rows = await evaluate_cases(client, [case], {"mode": "mix"})
        assert rows[0]["evidence_recall"] == (1 if chunks else None)
        if chunks:
            chunks.clear()
            missing = await evaluate_cases(client, [case], {"mode": "mix"})
            assert missing[0]["evidence_recall"] == 0
            assert missing[0]["supporting_evidence_completeness"] is False


def test_bad_gold_path_does_not_report_vacuous_success():
    case, _, _, _ = path_fixture()
    for replacement in [
        {"nodes": []},
        {"nodes": ["A", "B"], "supporting_chunk_ids": ["unknown"]},
    ]:
        bad_case = copy.deepcopy(case)
        bad_case["expected_paths"] = [replacement]
        with pytest.raises(ValueError, match="Paths"):
            validate_cases([bad_case])
    with pytest.raises(ValueError, match="unique"):
        validate_cases([case, case])


async def test_answer_debug_modes_are_rejected_before_http():
    async with httpx.AsyncClient(base_url="http://test/") as client:
        with pytest.raises(ValueError, match="debug"):
            await evaluate_cases(
                client,
                [{"query": "Which pump?", "expected_files": []}],
                {"only_need_context": True},
                answers=True,
            )


def test_path_level_source_list_cannot_invent_edge_provenance():
    case, chunks, edges, paths = path_fixture()
    for edge in paths[0]["edges"]:
        edge["chunk_ids"] = ["distractor"]
    metrics = evidence_metrics(chunks, edges, case, 10, paths)
    assert metrics["path_structure_completeness"] == 1
    assert metrics["supporting_path_completeness"] == 0


async def test_rescore_command_never_constructs_an_http_client(tmp_path, monkeypatch):
    from argparse import Namespace
    from ontorag.evaluation.retrieval_benchmark import main

    case = {
        "id": "test",
        "query": "What is unknown?",
        "expected_files": [],
        "unanswerable": True,
    }
    row = {"id": "test", "answer": "Unknown", "references": [], "retrieval_seconds": 1}
    digest = human_metrics(row["answer"], row["references"], None, case)[
        "response_sha256"
    ]
    dataset = tmp_path / "cases.json"
    dataset.write_text(json.dumps({"cases": [case]}))
    results = tmp_path / "results.json"
    results.write_text(json.dumps({"profiles": {"mix": {"cases": [row]}}}))
    annotations = tmp_path / "annotations.json"
    annotations.write_text(
        json.dumps({"mix": {"test": {"response_sha256": digest, "abstained": True}}})
    )
    output = tmp_path / "reviewed.json"

    def forbidden(*args, **kwargs):
        raise AssertionError("Offline rescore must not construct a network client")

    monkeypatch.setattr(httpx, "AsyncClient", forbidden)
    await main(
        Namespace(
            dataset=str(dataset),
            case=None,
            annotations=str(annotations),
            rescore=str(results),
            output=str(output),
        )
    )
    assert (
        json.loads(output.read_text())["profiles"]["mix"]["summary"][
            "abstention_correct"
        ]
        == 1
    )
