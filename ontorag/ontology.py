"""Opt-in, deterministic entity/relation constraints for extraction and replay."""

from collections import Counter
from copy import deepcopy
import inspect
import logging

logger = logging.getLogger("ontorag")


class OntologyValidationError(ValueError):
    """Extraction policy could not certify a chunk; no graph write is allowed."""


class OntologyPolicy:
    """Filter records using explicit entity types and optional directed relation rules.

    Rules are (source_type, keyword, target_type) triples. At least one comma-
    separated relation keyword must match a rule. All matching is case-insensitive.
    Document taxonomy classes are deliberately not used as entity types.
    """

    def __init__(self, entity_types, relation_rules=None):
        self.entity_types = frozenset(
            str(v).strip().replace(" ", "").casefold() for v in entity_types
        )
        if not self.entity_types or "" in self.entity_types:
            raise ValueError("entity_types must contain nonempty labels")
        self.relation_rules = (
            frozenset(
                tuple(
                    str(v).strip().casefold()
                    if i == 1
                    else str(v).strip().replace(" ", "").casefold()
                    for i, v in enumerate(rule)
                )
                for rule in relation_rules
            )
            if relation_rules is not None
            else None
        )
        if self.relation_rules is not None and any(
            len(r) != 3 or not all(r) for r in self.relation_rules
        ):
            raise ValueError(
                "relation_rules must be nonempty type/keyword/type triples"
            )

    def __call__(self, chunk_id, text, nodes, edges):
        reasons = Counter()
        kept = {}
        for name, records in nodes.items():
            valid = [
                r
                for r in records
                if r.get("entity_type", "").casefold() in self.entity_types
            ]
            reasons["entity_type"] += len(records) - len(valid)
            if valid:
                kept[name] = valid
        relations = {}
        for pair, records in edges.items():
            if not all(name in kept for name in pair):
                reasons["missing_endpoint"] += len(records)
                continue
            accepted = []
            for record in records:
                keywords = {
                    v.strip().casefold() for v in record.get("keywords", "").split(",")
                }
                matches = self.relation_rules is None or any(
                    (
                        src["entity_type"].casefold(),
                        keyword,
                        tgt["entity_type"].casefold(),
                    )
                    in self.relation_rules
                    for src in kept[pair[0]]
                    for tgt in kept[pair[1]]
                    for keyword in keywords
                )
                if matches:
                    accepted.append(record)
                else:
                    reasons["relation_rule"] += 1
            if accepted:
                relations[pair] = accepted
        for reason, count in reasons.items():
            if count:
                logger.info(
                    "Ontology rejection chunk=%s reason=%s count=%d",
                    chunk_id,
                    reason,
                    count,
                )
        return kept, relations


async def validate_extraction(validator, chunk_id, chunk, nodes, edges):
    """Run a sync/async filter with immutable provenance and valid endpoints.

    Policies may remove records, but cannot inject or rewrite records. Core-generated
    multimodal records are injected after this boundary in ingestion and replay.
    """
    if validator is None:
        return nodes, edges
    from ontorag.utils import sanitize_text_for_encoding
    from ontorag.chunk_schema import strip_internal_multimodal_markup_for_extraction

    original_nodes, original_edges = deepcopy(nodes), deepcopy(edges)
    try:
        result = validator(
            chunk_id,
            sanitize_text_for_encoding(
                strip_internal_multimodal_markup_for_extraction(chunk["content"])
            ),
            deepcopy(nodes),
            deepcopy(edges),
        )
        if inspect.isawaitable(result):
            result = await result
        if (
            not isinstance(result, (tuple, list))
            or len(result) != 2
            or not all(isinstance(v, dict) for v in result)
        ):
            raise ValueError("validator must return two dictionaries")
        valid_nodes, valid_edges = result
        for values, original in (
            (valid_nodes, original_nodes),
            (valid_edges, original_edges),
        ):
            for key, records in values.items():
                if key not in original or not isinstance(records, list) or not records:
                    raise ValueError(
                        "validator must return nonempty subsets of extracted records"
                    )
                remaining = list(original[key])
                for record in records:
                    if record not in remaining:
                        raise ValueError(
                            "validator cannot rewrite records or provenance"
                        )
                    remaining.remove(record)
        # Removing an entity must never resurrect it as an UNKNOWN edge endpoint.
        valid_edges = {
            pair: records
            for pair, records in valid_edges.items()
            if all(name in valid_nodes for name in pair)
        }
        return valid_nodes, valid_edges
    except Exception as exc:
        raise OntologyValidationError(
            f"Extraction validation failed for chunk {chunk_id}"
        ) from exc
