"""Query guards reject reasoning-only generations before caching."""

import pytest

from ontorag import OntoRAG
from ontorag.base import QueryContextResult, QueryParam
from ontorag.exceptions import ReasoningOnlyResponseError
from ontorag.operate import kg_query, naive_query
from ontorag.utils import Tokenizer, TruncatedResponse

pytestmark = pytest.mark.offline

QUERY = "How do I reset the device?"
REASONING = "The manual says to hold the reset button; I should explain that."
ANSWER = "Hold the reset button for ten seconds."


class _FakeTokenizerImpl:
    def encode(self, content: str) -> list[int]:
        return [ord(ch) for ch in content]

    def decode(self, tokens: list[int]) -> str:
        return "".join(chr(token) for token in tokens)


class _RecordingKV:
    def __init__(self, cached_answer=None):
        self.global_config = {"enable_llm_cache": True}
        self.writes = []
        self._cached_answer = cached_answer

    async def get_by_id(self, _key):
        if self._cached_answer is None:
            return None
        return {"return": self._cached_answer, "create_time": 0}

    async def upsert(self, entries):
        self.writes.append(entries)


class _ChunksVDB:
    cosine_better_than_threshold = 0.0

    async def query(self, *_args, **_kwargs):
        return [
            {
                "id": "chunk-1",
                "content": "Hold the reset button for ten seconds.",
                "file_path": "device/reset.md",
            }
        ]


async def _inline_reasoning_only(*_args, **_kwargs):
    """A provider that puts the trace inline in ``content``: no binding sees it."""
    return f"<think>{REASONING}</think>"


def _config(query_llm) -> dict:
    return {
        "tokenizer": Tokenizer("fake", _FakeTokenizerImpl()),
        "role_llm_funcs": {"keyword": query_llm, "query": query_llm},
        "addon_params": {"language": "en"},
        "min_rerank_score": 0.0,
        "max_total_tokens": 4096,
    }


@pytest.fixture
def stub_query_context(monkeypatch):
    async def _fake_build_query_context(*_args, **_kwargs):
        return QueryContextResult(
            context="KG CONTEXT",
            raw_data={"metadata": {"processing_info": {"final_chunks_count": 1}}},
        )

    monkeypatch.setattr(
        "ontorag.operate._build_query_context", _fake_build_query_context
    )


def _kg_param(**kwargs) -> QueryParam:
    return QueryParam(
        mode="mix",
        enable_rerank=False,
        stream=False,
        hl_keywords=["reset"],
        ll_keywords=["device"],
        **kwargs,
    )


async def _kg_query(llm, cache):
    return await kg_query(
        QUERY, None, None, None, None, _kg_param(), _config(llm), hashing_kv=cache
    )


async def test_kg_query_rejects_inline_reasoning_only_answer(stub_query_context):
    cache = _RecordingKV()

    with pytest.raises(ReasoningOnlyResponseError):
        await _kg_query(_inline_reasoning_only, cache)

    assert cache.writes == []


async def test_naive_query_rejects_reasoning_only_answer_and_does_not_cache_it():
    cache = _RecordingKV()

    with pytest.raises(ReasoningOnlyResponseError):
        await naive_query(
            QUERY,
            _ChunksVDB(),
            QueryParam(mode="naive", enable_rerank=False, stream=False),
            _config(_inline_reasoning_only),
            hashing_kv=cache,
        )

    assert cache.writes == []


async def test_answer_with_reasoning_trace_is_still_returned_and_cached(
    stub_query_context,
):
    """Control: the intended enable_cot output (trace, then answer) is unchanged."""
    cache = _RecordingKV()
    response = f"<think>{REASONING}</think>{ANSWER}"

    async def _llm(*_args, **_kwargs):
        return response

    result = await _kg_query(_llm, cache)

    assert result.content == response
    assert len(cache.writes) == 1


async def test_truncated_partial_answer_is_still_returned(stub_query_context):
    """Control: a truncated answer with text keeps its best-effort salvage."""
    cache = _RecordingKV()

    async def _llm(*_args, **_kwargs):
        return TruncatedResponse("Hold the reset button for")

    result = await _kg_query(_llm, cache)

    assert result.content == "Hold the reset button for"
    assert cache.writes == []


class _BypassRAG:
    """Minimal stand-in exposing only what the bypass branch touches."""

    def __init__(self, llm_func):
        self._llm = llm_func

    def _build_global_config(self):
        return {"role_llm_funcs": {"query": self._llm}}


async def test_bypass_rejects_reasoning_only_answer():
    rag = _BypassRAG(_inline_reasoning_only)

    with pytest.raises(ReasoningOnlyResponseError):
        await OntoRAG.aquery_llm(
            rag, QUERY, param=QueryParam(mode="bypass", stream=False)
        )


async def test_bypass_answer_with_reasoning_trace_is_unchanged():
    response = f"<think>{REASONING}</think>{ANSWER}"

    async def _llm(*_args, **_kwargs):
        return response

    result = await OntoRAG.aquery_llm(
        _BypassRAG(_llm), QUERY, param=QueryParam(mode="bypass", stream=False)
    )

    assert result["llm_response"]["content"] == response


async def _naive_query(llm, cache):
    return await naive_query(
        QUERY,
        _ChunksVDB(),
        QueryParam(mode="naive", enable_rerank=False, stream=False),
        _config(llm),
        hashing_kv=cache,
    )


@pytest.mark.parametrize("run_query", [_kg_query, _naive_query], ids=["kg", "naive"])
async def test_cached_reasoning_only_answer_is_regenerated(
    stub_query_context, run_query
):
    """An entry written before the guard existed is a miss, not a replay: the
    answer is regenerated and overwrites it."""
    cache = _RecordingKV(cached_answer=f"<think>{REASONING}</think>")
    calls = []

    async def _llm(*_args, **_kwargs):
        calls.append(1)
        return ANSWER

    result = await run_query(_llm, cache)

    assert result.content == ANSWER
    assert len(calls) == 1
    assert len(cache.writes) == 1
    assert ANSWER in str(cache.writes)


@pytest.mark.parametrize("run_query", [_kg_query, _naive_query], ids=["kg", "naive"])
async def test_cached_answer_with_reasoning_trace_is_still_served(
    stub_query_context, run_query
):
    """Control: a cached trace-plus-answer is a hit; the LLM is not called."""
    cached = f"<think>{REASONING}</think>{ANSWER}"
    cache = _RecordingKV(cached_answer=cached)
    calls = []

    async def _llm(*_args, **_kwargs):
        calls.append(1)
        return "should not be generated"

    result = await run_query(_llm, cache)

    assert result.content == cached
    assert calls == []
    assert cache.writes == []
