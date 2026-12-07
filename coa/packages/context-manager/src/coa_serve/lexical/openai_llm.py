# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""GraphRAG's response LLM, on the model gateway.

GraphRAG's retrievers make one LLM call per retrieval (keyword extraction)
through ``GraphRAGConfig.response_llm``. That LLM is
:class:`coa_common.llm.llama_index_llm.OpenAICompatLlamaLLM`, and its tokens are
accounted in the call wrapper installed here: a call is attributed to the request bound on the calling thread, and a
call that cannot be attributed marks the requests in flight incomplete instead
of going uncounted.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import structlog
from coa_common.llm import ChatResult

from ..llm_usage import (
    REASON_PROVIDER_ERROR,
    current_tracker,
    is_untracked_graphrag_retrieval,
    note_unattributed_graphrag_call,
    record_usage,
)

logger = structlog.get_logger(__name__)

# Keyword extraction returns a short list; the toolkit's own default for a model string.
_RESPONSE_MAX_TOKENS = 4096
_RESPONSE_TIMEOUT_S = 120.0


def account_graphrag_call(model: str, call: Callable[[], ChatResult]) -> ChatResult:
    """Run one GraphRAG LLM call and record its tokens in the request's usage tracker."""
    tracker = current_tracker()
    if tracker is None:
        if not is_untracked_graphrag_retrieval():
            note_unattributed_graphrag_call()
        return call()
    handle = tracker.register_call("graphrag_llm", model)
    try:
        result = call()
    except BaseException:
        tracker.fail_call(handle, REASON_PROVIDER_ERROR)
        raise
    record_usage(tracker, handle, result.converse_usage())
    return result


def build_response_llm(model: str) -> Any:
    """Build GraphRAG's response LLM for ``model`` and install the usage accounting.

    Imports LlamaIndex, so call it only on the lexical path (as
    ``ensure_graphrag_configured`` does).
    """
    from coa_common.llm import llama_index_llm

    llama_index_llm.set_call_wrapper(account_graphrag_call)
    logger.info("graphrag_response_llm_openai_compatible", model=model)
    return llama_index_llm.make_llama_index_llm(model, max_tokens=_RESPONSE_MAX_TOKENS, timeout=_RESPONSE_TIMEOUT_S)
