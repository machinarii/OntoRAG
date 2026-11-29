import pytest
from unittest.mock import patch

from ontorag.base import QueryParam
from ontorag.operate import _parse_keywords_payload, extract_keywords_only


class _FakeKeywordModel:
    def model_dump(self):
        return {
            "high_level_keywords": ["AI"],
            "low_level_keywords": ["RAG", "Graph"],
        }


class _FakeTokenizer:
    def encode(self, content: str) -> list[int]:
        return [ord(ch) for ch in content]


class _FakeKVStorage:
    def __init__(self):
        self.global_config = {"enable_llm_cache": True}
        self._store = {}

    async def get_by_id(self, key):
        return self._store.get(key)

    async def upsert(self, entries):
        self._store.update(entries)


def _keyword_global_config(
    model: str, binding: str = "openai", keyword_func=None
) -> dict:
    return {
        "addon_params": {"language": "en"},
        "tokenizer": _FakeTokenizer(),
        "role_llm_funcs": {"keyword": keyword_func} if keyword_func else {},
        "llm_cache_identities": {
            "keyword": {
                "role": "keyword",
                "binding": binding,
                "model": model,
                "host": "https://api.example.com/v1",
            }
        },
    }


@pytest.mark.offline
def test_parse_keywords_payload_accepts_model_like_objects():
    is_valid, hl_keywords, ll_keywords = _parse_keywords_payload(_FakeKeywordModel())

    assert is_valid is True
    assert hl_keywords == ["AI"]
    assert ll_keywords == ["RAG", "Graph"]


@pytest.mark.offline
def test_parse_keywords_payload_extracts_json_from_wrapped_text():
    result = """
    analysis first
    {"high_level_keywords":"AI, Agents","low_level_keywords":["RAG","OntoRAG"]}
    trailing note
    """

    is_valid, hl_keywords, ll_keywords = _parse_keywords_payload(result)

    assert is_valid is True
    assert hl_keywords == ["AI", "Agents"]
    assert ll_keywords == ["RAG", "OntoRAG"]


@pytest.mark.offline
@pytest.mark.parametrize(
    "result",
    [
        '```json\n{"high_level_keywords":"AI, Agents","low_level_keywords":["RAG","OntoRAG"]}\n```',
        '```json {"high_level_keywords":"AI, Agents","low_level_keywords":["RAG","OntoRAG"]}```',
    ],
    ids=["multiline-fence", "single-line-fence"],
)
def test_parse_keywords_payload_strips_markdown_fence(result):
    """Keyword parsing shares utils.strip_markdown_code_fence; both multi-line
    and single-line (no interior newline) fences must be stripped."""
    is_valid, hl_keywords, ll_keywords = _parse_keywords_payload(result)

    assert is_valid is True
    assert hl_keywords == ["AI", "Agents"]
    assert ll_keywords == ["RAG", "OntoRAG"]


@pytest.mark.offline
def test_parse_keywords_payload_warns_when_json_repair_is_used():
    broken_result = (
        '{"high_level_keywords":"AI, Agents","low_level_keywords":["RAG","OntoRAG"]'
    )

    with patch("ontorag.operate.logger.warning") as mocked_warning:
        is_valid, hl_keywords, ll_keywords = _parse_keywords_payload(broken_result)

    assert is_valid is True
    assert hl_keywords == ["AI", "Agents"]
    assert ll_keywords == ["RAG", "OntoRAG"]
    mocked_warning.assert_called_once()
    assert (
        "Keyword extraction response required JSON repair"
        in mocked_warning.call_args[0][0]
    )


@pytest.mark.offline
@pytest.mark.asyncio
async def test_extract_keywords_only_accepts_empty_keyword_cache_without_requery():
    async def should_not_run(*_args, **_kwargs):
        raise AssertionError(
            "keyword LLM should not be called on a valid empty cache hit"
        )

    param = QueryParam()
    global_config = _keyword_global_config("model-a", keyword_func=should_not_run)

    with patch(
        "ontorag.operate.handle_cache",
        return_value=('{"high_level_keywords":[],"low_level_keywords":[]}', None),
    ):
        hl_keywords, ll_keywords = await extract_keywords_only(
            "hello",
            param,
            global_config,
            hashing_kv=None,
        )

    assert hl_keywords == []
    assert ll_keywords == []


@pytest.mark.offline
@pytest.mark.asyncio
async def test_extract_keywords_only_partitions_cache_by_keyword_llm_identity():
    cache = _FakeKVStorage()
    calls = 0

    async def keyword_model(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return (
            '{"high_level_keywords":["model-'
            + str(calls)
            + '"],"low_level_keywords":["rag"]}'
        )

    param = QueryParam()

    first_hl, first_ll = await extract_keywords_only(
        "same query",
        param,
        _keyword_global_config("model-a", keyword_func=keyword_model),
        hashing_kv=cache,
    )
    second_hl, second_ll = await extract_keywords_only(
        "same query",
        param,
        _keyword_global_config("model-b", keyword_func=keyword_model),
        hashing_kv=cache,
    )

    assert first_hl == ["model-1"]
    assert first_ll == ["rag"]
    assert second_hl == ["model-2"]
    assert second_ll == ["rag"]
    assert calls == 2
    assert len(cache._store) == 2


@pytest.mark.parametrize("prefix", ["{}\nLet me correct that: ", "Result #1: "])
def test_repeated_or_numbered_keyword_answer_recovers_real_keywords(prefix):
    response = prefix + '{"high_level_keywords": ["AI"], "low_level_keywords": ["RAG"]}'
    assert _parse_keywords_payload(response) == (True, ["AI"], ["RAG"])


@pytest.mark.parametrize(
    "response",
    [
        '[{"high_level_keywords": ["AI"]}]',
        '[{"high_level_keywords": ["AI"]},]',
    ],
)
def test_keyword_array_is_not_promoted_to_object(response):
    assert _parse_keywords_payload(response) == (False, [], [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode, formats",
    [
        ("auto", [{"type": "json_object"}, None]),
        ("none", [None]),
    ],
)
async def test_keyword_json_policy_recovers_provider_format_rejection(mode, formats):
    calls = []

    async def complete(prompt, **kwargs):
        calls.append((prompt, kwargs))
        if "response_format" in kwargs:
            raise ValueError("'response_format.type' must be 'json_schema' or 'text'")
        return '{"high_level_keywords": ["AI"], "low_level_keywords": []}'

    config = _keyword_global_config("model-a", keyword_func=complete)
    config["keyword_extraction_json_mode"] = mode
    cache = _FakeKVStorage()
    assert await extract_keywords_only("hello", QueryParam(), config, cache) == (
        ["AI"],
        [],
    )
    assert [kwargs.get("response_format") for _, kwargs in calls] == formats
    assert all(kwargs["_priority"] == calls[0][1]["_priority"] for _, kwargs in calls)
    assert len({prompt for prompt, _ in calls}) == 1
    # Successful normalized fallback is reusable; no second provider request.
    assert await extract_keywords_only("hello", QueryParam(), config, cache) == (
        ["AI"],
        [],
    )
    assert len(calls) == len(formats)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode, error",
    [
        ("json_object", ValueError("response_format unsupported")),
        ("auto", TimeoutError("response_format unsupported")),
        ("auto", ConnectionError("response_format unsupported")),
        ("auto", ValueError("invalid_request_error: context length exceeded")),
        (
            "auto",
            ValueError(
                "response_format requested; invalid_request_error: quota exceeded"
            ),
        ),
    ],
)
async def test_keyword_fallback_does_not_hide_other_errors(mode, error):
    from unittest.mock import AsyncMock

    complete = AsyncMock(side_effect=error)
    config = _keyword_global_config("model-a", keyword_func=complete)
    config["keyword_extraction_json_mode"] = mode
    with pytest.raises(type(error)) as caught:
        await extract_keywords_only("hello", QueryParam(), config)
    assert caught.value is error
    assert complete.await_count == 1


@pytest.mark.asyncio
async def test_keyword_fallback_failure_propagates_without_another_retry():
    from unittest.mock import AsyncMock

    failure = RuntimeError("provider unavailable")
    complete = AsyncMock(
        side_effect=[ValueError("response_format unsupported"), failure]
    )
    config = _keyword_global_config("model-a", keyword_func=complete)
    with pytest.raises(RuntimeError) as caught:
        await extract_keywords_only("hello", QueryParam(), config)
    assert caught.value is failure
    assert complete.await_count == 2


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_provider_failure_status_never_qualifies_for_format_retry(status):
    from ontorag.operate import _is_unsupported_response_format_error

    error = RuntimeError("response_format unsupported")
    error.status_code = status
    assert not _is_unsupported_response_format_error(error)


def test_keyword_json_mode_is_normalized_in_core_config(tmp_path, monkeypatch):
    from ontorag import OntoRAG
    from unittest.mock import AsyncMock

    monkeypatch.setenv("KEYWORD_EXTRACTION_JSON_MODE", " NONE ")
    rag = OntoRAG(
        working_dir=str(tmp_path),
        vector_storage="NoopVectorDBStorage",
        llm_model_func=AsyncMock(return_value="{}"),
    )
    assert rag.keyword_extraction_json_mode == "none"
    assert rag._build_global_config()["keyword_extraction_json_mode"] == "none"
    with pytest.raises(ValueError, match="KEYWORD_EXTRACTION_JSON_MODE"):
        OntoRAG(working_dir=str(tmp_path), keyword_extraction_json_mode="typo")
