"""Offline, label-based metrics; no model judge or inferred semantic support."""

import hashlib
import json
import math


def answer_digest(answer):
    """Bind a review to exactly the response that was reviewed."""
    return hashlib.sha256(answer.encode("utf-8")).hexdigest()


def evidence_metrics(chunks, relationships, case, k, evidence_paths=()):
    """Score labelled evidence and undirected paths in the returned context.

    Path labels describe required paths, not alternatives. Edge presence alone
    is insufficient: every labelled supporting source must also be retrieved.
    File labels deliberately measure at file granularity, never pretend to be
    chunk labels. Empty gold sets have no recall denominator.
    """
    field = "chunk_id" if "expected_chunk_ids" in case else "file_path"
    expected = set(case.get("expected_chunk_ids", case.get("expected_files", [])))
    ranked = list(dict.fromkeys(c[field] for c in chunks if c.get(field)))[:k]
    found = set(ranked)
    retained = {
        c["chunk_id"]: c.get(field)
        for c in chunks
        if c.get("chunk_id") and c.get(field) in found
    }
    edges = {
        frozenset((edge["src_id"], edge["tgt_id"]))
        for edge in relationships
        if edge.get("src_id") and edge.get("tgt_id")
    }
    structures, grounded = [], []
    for path in case.get("expected_paths", []):
        nodes = path["nodes"]
        complete = all(frozenset(pair) in edges for pair in zip(nodes, nodes[1:]))
        support_key = (
            "supporting_chunk_ids" if field == "chunk_id" else "supporting_files"
        )
        supporting = set(path[support_key])
        structures.append(complete)
        witnessed = False
        for candidate in evidence_paths:
            if candidate.get("entities") not in (nodes, list(reversed(nodes))):
                continue
            candidate_edges = candidate.get("edges", [])
            required_edges = {frozenset(pair) for pair in zip(nodes, nodes[1:])}
            witnessed_edges = {
                frozenset((edge.get("src_id"), edge.get("tgt_id")))
                for edge in candidate_edges
                if set(edge.get("chunk_ids", [])) & retained.keys()
            }
            edge_sources = {
                chunk_id
                for edge in candidate_edges
                if frozenset((edge.get("src_id"), edge.get("tgt_id"))) in required_edges
                for chunk_id in edge.get("chunk_ids", [])
            }
            source_ids = (
                set(candidate.get("chunk_ids", [])) & edge_sources & retained.keys()
            )
            witnessed_sources = {retained[chunk_id] for chunk_id in source_ids}
            if (
                all(
                    frozenset(pair) in witnessed_edges for pair in zip(nodes, nodes[1:])
                )
                and supporting <= witnessed_sources
            ):
                witnessed = True
                break
        grounded.append(witnessed)
    return {
        "evidence_unit": field,
        "evidence_precision": len(found & expected) / len(found) if found else None,
        "evidence_recall": len(found & expected) / len(expected) if expected else None,
        "supporting_evidence_completeness": expected <= found if expected else None,
        "path_structure_completeness": sum(structures) / len(structures)
        if structures
        else None,
        "supporting_path_completeness": sum(grounded) / len(grounded)
        if grounded
        else None,
    }


def human_metrics(answer, references, annotation, case):
    """Only score answer properties explicitly judged by a human.

    Reference lists contain available context, not necessarily citations made
    by the answer. A reviewer supplies claim/reference pairs and judges support.
    The score applies to those reviewed pairs, not to all possible claims.
    """
    result = {
        "answer_sha256": answer_digest(answer),
        "response_sha256": answer_digest(
            json.dumps(
                {"answer": answer, "references": references},
                sort_keys=True,
                ensure_ascii=False,
            )
        ),
        "citation_support": None,
        "human_labelled_citations": 0,
        "human_answer_correct": None,
        "abstained": None,
        "abstention_correct": None,
        "answered_unanswerable": None,
    }
    if annotation is None:
        return result
    if annotation.get("response_sha256") != result["response_sha256"]:
        raise ValueError(
            "Human annotation does not match the exact response SHA256 (answer and references)"
        )
    ids = {str(ref["reference_id"]) for ref in references if "reference_id" in ref}
    labels = annotation.get("citation_support", [])
    seen = set()
    for label in labels:
        pair = (label.get("claim"), str(label.get("reference_id")))
        if (
            not isinstance(pair[0], str)
            or not pair[0].strip()
            or pair[1] not in ids
            or type(label.get("supported")) is not bool
            or pair in seen
        ):
            raise ValueError(
                "Citation labels need unique claim/reference pairs and boolean support"
            )
        seen.add(pair)
    for key in ("abstained", "answer_correct"):
        if key in annotation and type(annotation[key]) is not bool:
            raise ValueError(f"Human label {key} must be boolean")
    abstained = annotation.get("abstained")
    expected_abstention = case.get("expected_abstention", case.get("unanswerable"))
    result.update(
        citation_support=sum(label["supported"] for label in labels) / len(labels)
        if labels
        else None,
        human_labelled_citations=len(labels),
        human_answer_correct=annotation.get("answer_correct"),
        abstained=abstained,
        abstention_correct=abstained == expected_abstention
        if abstained is not None and expected_abstention is not None
        else None,
        answered_unanswerable=not abstained
        if abstained is not None and case.get("unanswerable")
        else None,
    )
    return result


def measured_cost(payload):
    """Accept a deployment's actual meter only, with no pricing estimates."""
    cost = payload.get("cost_usd", payload.get("metadata", {}).get("cost_usd"))
    if cost is None:
        return None
    if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
        raise ValueError("Metered cost_usd must be finite and non-negative")
    return cost
