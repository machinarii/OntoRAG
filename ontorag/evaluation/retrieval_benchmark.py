"""Evaluate the real /query/data pipeline against human-labelled evidence.

    python -m ontorag.evaluation.retrieval_benchmark cases.json \
        --base-url http://localhost:9621 --output results.json

API credentials come from ONTORAG_API_KEY, never command-line arguments.
Cases name expected chunk IDs or source file paths in the indexed corpus.
No synthetic ranker or LLM judge is substituted for the retrieval pipeline.
"""

import argparse
import asyncio
import json
import math
import os
import time
from pathlib import Path

import httpx

from .evidence_metrics import evidence_metrics, human_metrics, measured_cost


def default_profiles():
    """Comparable modes plus one-variable ablations of mix; no hidden routing."""
    common = {
        "enable_rerank": True,
        "enable_lexical": False,
        "fuse_retrieval": False,
        "auto_route": False,
        "verify_answer": False,
        "retry_missing_evidence": False,
        "cache_retrieval": False,
        "graph_expansion_hops": 0,
        "enable_visual": False,
    }
    profiles = {
        mode: {**common, "mode": mode}
        for mode in ("naive", "local", "global", "hybrid", "mix")
    }
    for name, change in {
        "mix_without_rerank": {"enable_rerank": False},
        "mix_with_expansion": {"graph_expansion_hops": 2},
        "mix_with_verification": {"verify_answer": True},
        "mix_with_visual": {"enable_visual": True},
    }.items():
        profiles[name] = {**profiles["mix"], **change}
    return profiles


def validate_cases(cases):
    if not cases:
        raise ValueError("Dataset must contain cases")
    ids = set()
    for case in cases:
        identity = case.get("id", case.get("query"))
        if not isinstance(identity, str) or not identity.strip() or identity in ids:
            raise ValueError(
                "Cases need unique IDs (or unique queries when IDs are omitted)"
            )
        ids.add(identity)
        if not isinstance(case.get("query"), str) or not case["query"].strip():
            raise ValueError("Every case needs a query")
        field = (
            "expected_chunk_ids" if "expected_chunk_ids" in case else "expected_files"
        )
        labels = case.get(field)
        if not isinstance(labels, list) or any(
            not isinstance(v, str) or not v for v in labels
        ):
            raise ValueError(
                "Every case needs labelled expected_chunk_ids or expected_files"
            )
        for key in ("expected_abstention", "unanswerable"):
            if key in case and type(case[key]) is not bool:
                raise ValueError(f"{key} must be boolean")
        support_key = (
            "supporting_chunk_ids"
            if field == "expected_chunk_ids"
            else "supporting_files"
        )
        for path in case.get("expected_paths", []):
            nodes, support = path.get("nodes", []), path.get(support_key, [])
            if (
                not isinstance(nodes, list)
                or len(nodes) < 2
                or any(not isinstance(node, str) or not node for node in nodes)
                or not isinstance(support, list)
                or not support
                or any(
                    not isinstance(source, str) or source not in labels
                    for source in support
                )
            ):
                raise ValueError(
                    "Paths need at least two nodes and supporting sources in the gold evidence"
                )


def ranking_metrics(ranked, relevant, k):
    ranked = list(dict.fromkeys(ranked))[:k]
    relevant = set(relevant)
    gains = [int(item in relevant) for item in ranked]
    dcg = sum(gain / math.log2(i + 2) for i, gain in enumerate(gains))
    ideal = sum(1 / math.log2(i + 2) for i in range(min(k, len(relevant))))
    return {
        "recall": sum(gains) / len(relevant) if relevant else None,
        "reciprocal_rank": next(
            (1 / (i + 1) for i, gain in enumerate(gains) if gain), 0
        )
        if relevant
        else None,
        "ndcg": dcg / ideal if ideal else None,
        "unexpected_evidence": bool(ranked) if not relevant else None,
    }


async def evaluate_cases(client, cases, options, k=10, answers=False, annotations=None):
    validate_cases(cases)
    if k < 1:
        raise ValueError("k must be positive")
    results = []
    for case in cases:
        # Profile overrides win so an ablation cannot silently be cancelled by
        # a per-case option. Save the actual request for reproducible comparisons.
        request = {**case.get("options", {}), **options, "query": case["query"]}
        if answers and (
            request.get("only_need_context") or request.get("only_need_prompt")
        ):
            raise ValueError(
                "Answer evaluation requires generation, not context/prompt debug output"
            )
        started = time.perf_counter()
        response = await client.post("query/data", json=request)
        response.raise_for_status()
        payload = response.json()
        retrieval_seconds = time.perf_counter() - started
        if (
            payload.get("status") == "failure"
            and payload.get("metadata", {}).get("failure_reason") != "no_results"
        ):
            raise RuntimeError(
                f"Retrieval failed for {case['query']}: {payload.get('message')}"
            )
        chunks = payload.get("data", {}).get("chunks", [])
        field = "chunk_id" if "expected_chunk_ids" in case else "file_path"
        expected = case.get("expected_chunk_ids", case.get("expected_files", []))
        ranked = [chunk[field] for chunk in chunks if field in chunk]
        item = {
            "id": case.get("id", case["query"]),
            "query": case["query"],
            "category": case.get("category"),
            "request": request,
            "ranked": ranked,
            **ranking_metrics(ranked, expected, k),
            **evidence_metrics(
                chunks,
                payload.get("data", {}).get("relationships", []),
                case,
                k,
                payload.get("data", {}).get("evidence_paths", []),
            ),
            "retrieval_seconds": retrieval_seconds,
            "retrieval_cost_usd": measured_cost(payload),
            "context_characters": sum(len(c.get("content", "")) for c in chunks),
            "processing_info": payload.get("metadata", {}).get("processing_info", {}),
            "evidence_paths": payload.get("data", {}).get("evidence_paths", []),
        }
        if answers:
            answer_started = time.perf_counter()
            answer_response = await client.post(
                "query",
                json={
                    **request,
                    "stream": False,
                    "include_references": True,
                    "include_chunk_content": True,
                },
            )
            answer_response.raise_for_status()
            answer = answer_response.json()
            text = answer.get("response", "")
            item.update(
                answer=text,
                answer_seconds=time.perf_counter() - answer_started,
                references=answer.get("references") or [],
                verification=answer.get("verification"),
                llm_generated=answer.get("llm_generated"),
            )
            expected_text = case.get("expected_answer_substrings")
            item["answer_matches_labels"] = (
                all(part.casefold() in text.casefold() for part in expected_text)
                if expected_text
                else None
            )
            item.update(
                human_metrics(
                    text, item["references"], (annotations or {}).get(item["id"]), case
                )
            )
            expected_files = set(case.get("expected_files", []))
            cited_files = {ref["file_path"] for ref in answer.get("references") or []}
            item["reference_recall"] = (
                len(expected_files & cited_files) / len(expected_files)
                if expected_files
                else None
            )
            # Cost is absent unless a deployment explicitly meters it; never
            # report fabricated zero-cost or token estimates as measurements.
            item["answer_cost_usd"] = measured_cost(answer)
        costs = [item["retrieval_cost_usd"]]
        if answers:
            costs.append(item["answer_cost_usd"])
        item["cost_usd"] = sum(costs) if all(c is not None for c in costs) else None
        results.append(item)
    return results


def summarize(rows):
    def mean(key):
        values = [row[key] for row in rows if row.get(key) is not None]
        return sum(values) / len(values) if values else None

    def p95(key):
        values = sorted(row[key] for row in rows if row.get(key) is not None)
        return values[math.ceil(0.95 * len(values)) - 1] if values else None

    costs = [row["cost_usd"] for row in rows if row.get("cost_usd") is not None]
    return {
        "cases": len(rows),
        **{
            key: mean(key)
            for key in (
                "recall",
                "reciprocal_rank",
                "ndcg",
                "context_characters",
                "answer_matches_labels",
                "answered_unanswerable",
                "unexpected_evidence",
                "reference_recall",
                "evidence_precision",
                "evidence_recall",
                "supporting_evidence_completeness",
                "path_structure_completeness",
                "supporting_path_completeness",
                "citation_support",
                "human_answer_correct",
                "abstention_correct",
                "abstained",
                "cost_usd",
            )
        },
        "p95_retrieval_seconds": p95("retrieval_seconds"),
        "p95_answer_seconds": p95("answer_seconds"),
        "fully_metered_cases": len(costs),
        "total_cost_usd": sum(costs) if rows and len(costs) == len(rows) else None,
        "human_labelled_citations": sum(
            row.get("human_labelled_citations", 0) for row in rows
        ),
        "human_labelled_abstentions": sum(
            row.get("abstained") is not None for row in rows
        ),
        "scored_cases": {
            key: sum(row.get(key) is not None for row in rows)
            for key in (
                "evidence_precision",
                "evidence_recall",
                "supporting_path_completeness",
                "citation_support",
                "human_answer_correct",
                "abstention_correct",
            )
        },
    }


async def main(args):
    dataset = json.loads(Path(args.dataset).read_text())
    cases = dataset["cases"]
    if args.case:
        cases = [case for case in cases if case.get("id", case["query"]) in args.case]
        missing = set(args.case) - {case.get("id", case["query"]) for case in cases}
        if missing:
            raise ValueError(f"Unknown cases: {sorted(missing)}")
    validate_cases(cases)
    annotations = (
        json.loads(Path(args.annotations).read_text()) if args.annotations else {}
    )
    if args.rescore:
        output = json.loads(Path(args.rescore).read_text())
        apply_annotations(output, cases, annotations)
        Path(args.output).write_text(json.dumps(output, indent=2, ensure_ascii=False))
        return
    headers = (
        {"X-API-Key": os.environ["ONTORAG_API_KEY"]}
        if os.getenv("ONTORAG_API_KEY")
        else {}
    )
    profiles = dataset.get("profiles", default_profiles())
    if args.profile:
        missing = set(args.profile) - profiles.keys()
        if missing:
            raise ValueError(f"Unknown profiles: {sorted(missing)}")
        profiles = {
            name: options for name, options in profiles.items() if name in args.profile
        }
    output = {
        "k": args.k,
        "dataset": args.dataset,
        "prerequisites": dataset.get("prerequisites", []),
        "profiles": {},
    }
    async with httpx.AsyncClient(
        base_url=args.base_url.rstrip("/") + "/", headers=headers, timeout=args.timeout
    ) as client:
        for name, options in profiles.items():
            rows = await evaluate_cases(
                client, cases, options, args.k, args.answers, annotations.get(name)
            )
            output["profiles"][name] = {"summary": summarize(rows), "cases": rows}
    Path(args.output).write_text(json.dumps(output, indent=2, ensure_ascii=False))


def apply_annotations(output, cases, annotations):
    """Review saved answers offline, without paying for or changing a response."""
    by_id = {case.get("id", case["query"]): case for case in cases}
    if annotations.keys() - output["profiles"].keys():
        raise ValueError("Annotations name a profile absent from the saved run")
    for name, profile in output["profiles"].items():
        labels = annotations.get(name, {})
        if labels.keys() - {row["id"] for row in profile["cases"]}:
            raise ValueError("Annotations name a case absent from the saved run")
        for row in profile["cases"]:
            if row["id"] in labels:
                if "answer" not in row:
                    raise ValueError("Saved run contains no answer to review")
                if row["id"] not in by_id:
                    raise ValueError(
                        "Annotated case is absent from the supplied dataset"
                    )
                row.update(
                    human_metrics(
                        row["answer"],
                        row["references"],
                        labels[row["id"]],
                        by_id[row["id"]],
                    )
                )
        profile["summary"] = summarize(profile["cases"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset")
    parser.add_argument("--base-url", default="http://localhost:9621")
    parser.add_argument("--output", default="retrieval-results.json")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--answers", action="store_true")
    parser.add_argument(
        "--annotations",
        help="Human labels keyed by profile then case ID, bound to response SHA256",
    )
    parser.add_argument(
        "--rescore",
        help="Apply annotations to a saved results file without making API calls",
    )
    parser.add_argument(
        "--profile", action="append", help="Run only named profiles (repeatable)"
    )
    parser.add_argument(
        "--case", action="append", help="Run only named cases (repeatable)"
    )
    args = parser.parse_args()
    if args.k < 1:
        parser.error("--k must be positive")
    asyncio.run(main(args))
