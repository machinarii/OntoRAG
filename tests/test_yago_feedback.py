"""Durable, human-reviewed taxonomy corrections and reproducible releases."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock

import pytest

from ontorag.taxonomy import DocumentClassifier, TaxonomyFeedbackStore
from ontorag.taxonomy.constants import UNCATEGORIZED_IRI
from ontorag.taxonomy.supervised import NaiveBayesClassPrior

pytestmark = pytest.mark.offline

A, B, C = "class:Hardware", "class:Software", "class:Robotics"


@pytest.fixture
def store(tmp_path):
    store = TaxonomyFeedbackStore(tmp_path / "feedback.json")
    store.set_vocabulary({A: "Hardware", B: "Software"}, reviewer="reviewer-1")
    store.publish_snapshot(reviewer="reviewer-1")
    return store


def classifier(store, response=None, **kwargs):
    llm = AsyncMock(
        return_value=json.dumps(response or {"assignments": [{"iri": B, "score": 0.9}]})
    )
    instance = DocumentClassifier(
        vector_storage=object(), llm_func=llm, feedback_store=store, **kwargs
    )
    instance._gather_candidates = AsyncMock(
        return_value=[
            {"iri": A, "label": "Hardware", "score": 0.8},
            {"iri": B, "label": "Software", "score": 0.7},
            {"iri": C, "label": "Robotics", "score": 0.6},
        ]
    )
    return instance, llm


async def test_correction_survives_restart_repeat_and_keeps_inference_separate(store):
    model, llm = classifier(store)
    inferred = await model.classify("firmware", document_id="doc-1")
    assert inferred[0]["iri"] == B
    revision = store.confirm("doc-1", "firmware", [{"iri": A}], reviewer="reviewer-1")
    restarted = TaxonomyFeedbackStore(store.path)
    model, llm = classifier(restarted)
    for _ in range(2):
        result = await model.classify_detailed("firmware", document_id="doc-1")
        assert result.assignments == [{"iri": A, "label": "Hardware", "score": 1.0}]
        assert result.source == "confirmed"
        assert result.feedback_revision == revision
    llm.assert_not_called()
    assert restarted.inspect()["inferred"]["doc-1"]["assignments"] == inferred
    assert [e["kind"] for e in restarted.inspect()["history"]].count("confirm") == 1


async def test_predictions_and_proposals_never_train_without_review(store):
    model, _ = classifier(
        store,
        {"assignments": [{"iri": B, "score": 0.95}], "suggested_names": ["Robotics"]},
    )
    await model.classify("robot controllers", document_id="doc-1")
    await model.classify("robot controllers", document_id="doc-1")
    state = store.inspect()
    assert state["confirmed"] == {}
    assert len(state["proposals"]) == 1
    proposal_id, proposal = next(iter(state["proposals"].items()))
    assert proposal["status"] == "pending"
    assert proposal["document_ids"] == ["doc-1"]
    snapshot_id = store.publish_snapshot(reviewer="reviewer-1")
    assert store.inspect()["snapshots"][snapshot_id]["prior"]["example_counts"] == {}
    store.review_proposal(proposal_id, reviewer="reviewer-1", iri=C)
    assert store.inspect()["vocabulary"][C] == "Robotics"
    snapshot_id = store.publish_snapshot(reviewer="reviewer-1")
    assert store.inspect()["snapshots"][snapshot_id]["prior"]["example_counts"] == {}
    assert store.inspect()["confirmed"] == {}


def test_revision_history_revoke_and_exact_pair_rollback(store):
    first_revision = store.confirm(
        "doc-1", "circuit board solder", [{"iri": A}], reviewer="reviewer-1"
    )
    v1 = store.publish_snapshot(reviewer="reviewer-1")
    first = store.classification_context("unseen")["snapshot"]
    prior1 = NaiveBayesClassPrior.from_dict(first["prior"])
    store.set_vocabulary({B: "Programs"}, reviewer="reviewer-1")
    second_revision = store.confirm(
        "doc-1", "software source compiler", [{"iri": B}], reviewer="reviewer-1"
    )
    v2 = store.publish_snapshot(reviewer="reviewer-1")
    assert v1 != v2
    store.revoke("doc-1", reviewer="reviewer-1", reason="Incorrect document")
    v3 = store.publish_snapshot(reviewer="reviewer-1")
    assert store.inspect()["snapshots"][v3]["prior"]["example_counts"] == {}
    store.activate_snapshot(v1, reviewer="reviewer-1")
    restored = TaxonomyFeedbackStore(store.path).classification_context("doc-1")
    assert restored["confirmed"] is None  # rollback never resurrects a review
    assert restored["snapshot_id"] == v1
    assert restored["snapshot"] == first
    assert store.inspect()["vocabulary"] == {A: "Hardware", B: "Software"}
    assert NaiveBayesClassPrior.from_dict(restored["snapshot"]["prior"]).predict_proba(
        "circuit board"
    ) == prior1.predict_proba("circuit board")
    events = [e for e in store.inspect()["history"] if e["kind"] == "confirm"]
    assert [e["revision"] for e in events] == [first_revision, second_revision]
    assert [e["assignments"][0]["iri"] for e in events] == [A, B]


async def test_published_prior_is_used_and_rollback_filters_candidates(store):
    model, llm = classifier(store)
    store.confirm("doc-1", "board circuit", [{"iri": A}], reviewer="reviewer-1")
    old = store.publish_snapshot(reviewer="reviewer-1")
    inferred = await model.classify_detailed("board circuit", document_id="new")
    assert inferred.assignments[0]["iri"] == A
    assert inferred.snapshot_id == old
    llm.assert_not_called()
    store.revoke("doc-1", reviewer="reviewer-1")
    store.set_vocabulary({B: "Software"}, reviewer="reviewer-1")
    latest = store.publish_snapshot(reviewer="reviewer-1")
    inferred = await model.classify_detailed("board circuit", document_id="new")
    assert inferred.snapshot_id == latest
    assert {c["iri"] for c in inferred.candidates} == {B}
    assert llm.call_count == 1
    store.activate_snapshot(old, reviewer="reviewer-1")
    assert (await model.classify("board circuit", document_id="new"))[0]["iri"] == A
    assert llm.call_count == 1


async def test_human_review_committed_during_llm_call_wins(store):
    model, llm = classifier(store)

    async def review_during_call(*args, **kwargs):
        await asyncio.to_thread(
            store.confirm, "doc-1", "board", [{"iri": A}], reviewer="reviewer-1"
        )
        return json.dumps({"assignments": [{"iri": B, "score": 0.9}]})

    llm.side_effect = review_during_call
    result = await model.classify_detailed("board", document_id="doc-1")
    assert result.source == "confirmed"
    assert result.assignments[0]["iri"] == A
    assert store.inspect()["inferred"]["doc-1"]["assignments"][0]["iri"] == B


def test_rejected_proposals_stay_rejected_and_alias_does_not_rename(store):
    store.record_inference("doc-1", [], ["Chips", "Computing"], snapshot_id=None)
    proposals = store.inspect()["proposals"]
    chip_id = next(key for key, p in proposals.items() if p["name"] == "Chips")
    computing_id = next(key for key, p in proposals.items() if p["name"] == "Computing")
    store.review_proposal(chip_id, reviewer="reviewer-1")
    store.review_proposal(computing_id, reviewer="reviewer-1", iri=B)
    store.record_inference("doc-2", [], ["chips"], snapshot_id=None)
    assert store.inspect()["proposals"][chip_id]["status"] == "rejected"
    assert store.inspect()["vocabulary"][B] == "Software"
    with pytest.raises(ValueError, match="already been reviewed"):
        store.review_proposal(chip_id, reviewer="reviewer-1", iri=C)


def test_bad_input_and_failed_replace_leave_previous_revision_intact(
    store, monkeypatch
):
    before = store.inspect()
    with pytest.raises(ValueError, match="outside"):
        store.confirm("bad", "text", [{"iri": C}], reviewer="reviewer-1")
    assert store.inspect() == before

    def fail_replace(*args):
        raise OSError("simulated disk error")

    monkeypatch.setattr("ontorag.taxonomy.feedback.os.replace", fail_replace)
    with pytest.raises(OSError, match="disk error"):
        store.confirm("doc-1", "text", [{"iri": A}], reviewer="reviewer-1")
    assert TaxonomyFeedbackStore(store.path).inspect() == before
    assert list(store.path.parent.glob(".feedback-*")) == []


def test_independent_store_instances_do_not_lose_concurrent_reviews(store):
    def confirm(index):
        return TaxonomyFeedbackStore(store.path).confirm(
            f"doc-{index}", "board", [{"iri": A}], reviewer="reviewer-1"
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        revisions = list(pool.map(confirm, range(12)))
    state = store.inspect()
    assert len(state["confirmed"]) == 12
    assert len(set(revisions)) == 12
    assert [e["revision"] for e in state["history"]] == list(
        range(1, state["revision"] + 1)
    )


def test_uncategorized_confirmation_does_not_train_prior(store):
    store.confirm("doc-1", "ambiguous", [{"iri": UNCATEGORIZED_IRI}], reviewer="r")
    snapshot_id = store.publish_snapshot(reviewer="r")
    assert store.inspect()["snapshots"][snapshot_id]["prior"]["example_counts"] == {}


async def test_feedback_requires_identity_and_published_snapshot(tmp_path):
    store = TaxonomyFeedbackStore(tmp_path / "empty.json")
    model, llm = classifier(store)
    with pytest.raises(ValueError, match="document_id"):
        await model.classify("text")
    with pytest.raises(ValueError, match="Publish"):
        await model.classify("text", document_id="doc-1")
    llm.assert_not_called()
    with pytest.raises(ValueError, match="not both"):
        classifier(store, prior=NaiveBayesClassPrior())


def test_corruption_and_unknown_schema_never_reset_feedback(store):
    for raw in ['{"schema": 99}', '{"schema": 1,']:
        store.path.write_text(raw)
        with pytest.raises(ValueError):
            store.set_vocabulary({A: "Hardware"}, reviewer="reviewer-1")
        assert store.path.read_text() == raw
