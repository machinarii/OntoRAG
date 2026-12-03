import sys

if sys.version_info < (3, 9):
    pass
else:
    pass

import pipmaster as pm  # Pipmaster for dynamic library install

# install specific modules
if not pm.is_installed("openai"):
    pm.install("openai")

from openai import (
    AsyncOpenAI,
    APIConnectionError,
    InternalServerError,
    APITimeoutError,
)
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
    retry_if_exception,
)

from ontorag.llm.openai import (
    _is_retryable_rate_limit_error,
    _is_transient_status_error,
)

from ontorag.utils import (
    wrap_embedding_func_with_attrs,
)


import numpy as np


@wrap_embedding_func_with_attrs(
    embedding_dim=2048, max_token_size=8192, model_name="nvidia_embedding_model"
)
@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=4, max=60),
    retry=retry_if_exception(_is_retryable_rate_limit_error)
    | retry_if_exception_type(
        (APIConnectionError, APITimeoutError, InternalServerError)
    )
    | retry_if_exception(_is_transient_status_error),
    reraise=True,
)
async def nvidia_openai_embed(
    texts: list[str],
    model: str = "nvidia/llama-3.2-nv-embedqa-1b-v1",
    # refer to https://build.nvidia.com/nim?filters=usecase%3Ausecase_text_to_embedding
    base_url: str = "https://integrate.api.nvidia.com/v1",
    api_key: str = None,
    input_type: str = "passage",  # query for retrieval, passage for embedding
    trunc: str = "NONE",  # NONE or START or END
    encode: str = "float",  # float or base64
) -> np.ndarray:
    client_kwargs = {"max_retries": 0}
    if base_url is not None:
        client_kwargs["base_url"] = base_url
    if api_key:
        client_kwargs["api_key"] = api_key

    openai_async_client = AsyncOpenAI(**client_kwargs)
    # Hold the client in an async-with so its httpx connection pool is
    # released on every exit path (success, error, and each @retry attempt),
    # instead of leaking one pool per call until GC. Mirrors ``openai_embed``.
    async with openai_async_client:
        response = await openai_async_client.embeddings.create(
            model=model,
            input=texts,
            encoding_format=encode,
            extra_body={"input_type": input_type, "truncate": trunc},
        )
        rows = response.data
        if len(rows) != len(texts):
            raise ValueError("NVIDIA embedding response count does not match input")
        indices = [getattr(row, "index", None) for row in rows]
        if any(index is not None for index in indices):
            if any(type(index) is not int for index in indices) or sorted(
                indices
            ) != list(range(len(texts))):
                raise ValueError("NVIDIA embedding response has invalid indices")
            rows = sorted(rows, key=lambda row: row.index)
        return np.array([dp.embedding for dp in rows])
