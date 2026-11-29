"""Bounded, opt-in graph walks grounded in authoritative chunk tracking."""

import asyncio
import re

from ontorag.utils import make_relation_chunk_key


class ExpansionBudgetExceeded(Exception):
    pass


async def expand_graph(query, seeds, graph, chunks, runtime, param):
    """Return ranked paths and chunks, or ordinary-retrieval fallback on exhaustion.

    No graph descriptions are promoted into context. Each traversed edge needs a
    tracking row and a surviving, filtered source chunk. Missing tracking is not
    repaired from the graph's truncated source_id. High-degree hubs are skipped
    before adjacency is fetched. All additional storage reads count toward budget.
    """
    report = {"status": "disabled", "calls": 0, "candidates": 0}
    if not param.graph_expansion_hops:
        return [], [], report
    if runtime is None:
        return [], [], {**report, "status": "unavailable"}
    limit = param.graph_expansion_max_candidates

    async def read(method, *args):
        if report["calls"] >= param.graph_expansion_max_calls:
            raise ExpansionBudgetExceeded
        report["calls"] += 1
        return await method(*args)

    async def walk():
        frontier = [
            ([r["entity_name"]], []) for r in seeds[:limit] if r.get("entity_name")
        ]
        visited = set()
        paths, evidence = [], {}
        query_terms = set(re.findall(r"\w+", query.casefold()))
        for _ in range(param.graph_expansion_hops):
            if not frontier:
                break
            names = list(dict.fromkeys(names[-1] for names, _ in frontier))
            degrees = await read(graph.node_degrees_batch, names)
            # A batch can contain at most limit edges in total, including hubs.
            allowed, degree_total = [], 0
            for name in names:
                degree = degrees.get(name)
                if (
                    not isinstance(degree, int)
                    or degree < 0
                    or degree_total + degree > limit
                ):
                    continue
                allowed.append(name)
                degree_total += degree
            if not allowed:
                break
            adjacent = await read(graph.get_nodes_edges_batch, allowed)
            if sum(len(v) for v in adjacent.values()) > limit:
                raise ExpansionBudgetExceeded  # degree changed since the preflight
            candidates = []
            for names, prior in frontier:
                for edge in adjacent.get(names[-1], []):
                    a, b = edge
                    if names[-1] not in edge:
                        continue
                    target = b if a == names[-1] else a
                    key = tuple(sorted((a, b)))
                    if target in names or key in visited:
                        continue
                    visited.add(key)
                    candidates.append((names + [target], prior, a, b))
            report["candidates"] += len(candidates)
            if report["candidates"] > limit:
                raise ExpansionBudgetExceeded
            if not candidates:
                break
            keys = [make_relation_chunk_key(a, b) for _, _, a, b in candidates]
            anchors = await read(runtime.rag.relation_chunks.get_by_ids, keys)
            if len(anchors) != len(keys):
                raise ValueError("Incomplete graph expansion tracking read")
            # Cap once, then reuse exactly this bounded provenance at every stage.
            bounded_anchors = []
            for anchor in anchors:
                ids = (anchor or {}).get("chunk_ids", [])
                if not isinstance(ids, list) or any(
                    not isinstance(cid, str) for cid in ids[:limit]
                ):
                    raise ValueError("Malformed graph expansion tracking row")
                bounded_anchors.append({"chunk_ids": list(dict.fromkeys(ids[:limit]))})
            anchors = bounded_anchors
            chunk_ids = list(
                dict.fromkeys(
                    cid
                    for anchor in anchors
                    if anchor
                    for cid in anchor.get("chunk_ids", [])[:limit]
                )
            )
            if len(chunk_ids) > limit:
                raise ExpansionBudgetExceeded
            rows = await read(chunks.get_by_ids, chunk_ids)
            if len(rows) != len(chunk_ids):
                raise ValueError("Incomplete graph expansion chunk read")
            rows = [
                {**row, "chunk_id": cid}
                for cid, row in zip(chunk_ids, rows)
                if row and row.get("content")
            ]
            rows = await read(runtime.filter_chunks, rows, param)
            eligible = {row["chunk_id"]: row for row in rows}
            frontier = []
            for (names, prior, a, b), anchor in zip(candidates, anchors):
                supported = [
                    cid
                    for cid in (anchor or {}).get("chunk_ids", [])
                    if cid in eligible
                ]
                if not supported:
                    continue
                edges = prior + [{"src_id": a, "tgt_id": b, "chunk_ids": supported}]
                ids = list(
                    dict.fromkeys(cid for edge in edges for cid in edge["chunk_ids"])
                )
                evidence.update(eligible)
                terms = set(
                    re.findall(
                        r"\w+",
                        " ".join(evidence[cid]["content"] for cid in ids).casefold(),
                    )
                )
                paths.append(
                    {
                        "entities": names,
                        "edges": edges,
                        "chunk_ids": ids,
                        "score": len(terms & query_terms) / max(1, len(query_terms)),
                    }
                )
                frontier.append((names, edges))
        paths.sort(key=lambda p: (-p["score"], len(p["edges"]), p["entities"]))
        ranked_ids = list(
            dict.fromkeys(cid for path in paths for cid in path["chunk_ids"])
        )
        return paths, [
            {**evidence[cid], "source_type": "graph_expansion"} for cid in ranked_ids
        ]

    deadline = asyncio.timeout(param.graph_expansion_timeout)
    try:
        async with deadline:
            paths, rows = await walk()
        report["status"] = "complete"
        return paths, rows, report
    except ExpansionBudgetExceeded:
        return [], [], {**report, "status": "budget_exhausted"}
    except TimeoutError:
        if not deadline.expired():
            raise
        return [], [], {**report, "status": "budget_exhausted"}
