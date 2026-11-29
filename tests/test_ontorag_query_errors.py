"""Library callers distinguish empty retrieval from an operational failure."""

from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from ontorag import OntoRAG
from ontorag.base import QueryParam, QueryResult
from ontorag.prompt import PROMPTS

pytestmark = [pytest.mark.offline, pytest.mark.asyncio]


def _rag():
    rag = SimpleNamespace(
        _build_global_config=lambda: {},
        _query_done=AsyncMock(),
        chunk_entity_relation_graph=None,
        entities_vdb=None,
        relationships_vdb=None,
        text_chunks=None,
        chunks_vdb=None,
        llm_response_cache=None,
    )
    rag.aquery_llm = partial(OntoRAG.aquery_llm, rag)
    return rag


@pytest.mark.parametrize("method", ["aquery", "aquery_llm", "aquery_data"])
@pytest.mark.parametrize("mode", ["mix", "naive"])
async def test_original_retrieval_exception_reaches_caller(monkeypatch, method, mode):
    failure = TimeoutError("synthetic retrieval timeout")
    monkeypatch.setattr(
        f"ontorag.ontorag.{'naive_query' if mode == 'naive' else 'kg_query'}",
        AsyncMock(side_effect=failure),
    )
    with pytest.raises(TimeoutError) as caught:
        await getattr(OntoRAG, method)(_rag(), "Find evidence", QueryParam(mode=mode))
    assert caught.value is failure


@pytest.mark.parametrize("empty", [None, QueryResult(content=PROMPTS["fail_response"])])
@pytest.mark.parametrize("method", ["aquery_llm", "aquery_data"])
async def test_empty_retrieval_keeps_no_results_envelope(monkeypatch, method, empty):
    monkeypatch.setattr("ontorag.ontorag.kg_query", AsyncMock(return_value=empty))
    result = await getattr(OntoRAG, method)(_rag(), "Find evidence", QueryParam())
    assert result["status"] == "failure"
    assert result["metadata"]["failure_reason"] == "no_results"
    if method == "aquery_llm":
        assert result["llm_response"]["content"] == PROMPTS["fail_response"]
        assert result["llm_response"]["llm_generated"] is False


async def test_answer_wrapper_returns_no_results_text(monkeypatch):
    monkeypatch.setattr("ontorag.ontorag.kg_query", AsyncMock(return_value=None))
    assert await OntoRAG.aquery(_rag(), "Find evidence") == PROMPTS["fail_response"]


async def test_stream_exception_reaches_library_consumer(monkeypatch):
    failure = TimeoutError("synthetic stream timeout")

    async def stream():
        yield "partial answer"
        raise failure

    monkeypatch.setattr(
        "ontorag.ontorag.kg_query",
        AsyncMock(
            return_value=QueryResult(
                response_iterator=stream(),
                is_streaming=True,
                raw_data={"status": "success", "data": {}},
            )
        ),
    )
    response = await OntoRAG.aquery(_rag(), "Find evidence", QueryParam(stream=True))
    assert await anext(response) == "partial answer"
    with pytest.raises(TimeoutError) as caught:
        await anext(response)
    assert caught.value is failure
