"""How long a stalled judge call can hold its thread: the judge CLIENT's bounds.

``deadlines.DeadlineEvaluator`` stops WAITING for a judge call after ``eval_judge_deadline_s``
(300 s by default), but the abandoned call keeps its thread and connection until the client
itself gives up. With the OpenAI client's defaults (600 s, 2 retries) that is 30 min. These
bounds cut it to about 1–2× the judge deadline: ``JUDGE_OPENAI_TIMEOUT_S`` per request — it
must also cover a judge that answers unstreamed, all at once — and
``JUDGE_CLIENT_ATTEMPTS − 1`` retries: worst case ``2 × 300 = 600 s``.

The engine's own transient retries (``engine_core.JUDGE_TRANSIENT_ATTEMPTS``) do not multiply
this: each attempt runs under the deadline wrapper, and ``JudgeDeadlineExceeded`` is not
retried. Client config only: no judge prompt is involved, so the judge fingerprint does not
move with it.

Behind a response-timeout proxy (the ``litellm`` provider behind CloudFront,
origin response timeout 120 s): the judge's requests STREAM whenever the catalog row says
``streaming`` (``OpenAIModel(stream=True)``, every Agent turn is one
``chat.completions.create(stream=True)`` — pinned by ``test_judge_openai_streaming``), and a
proxy response timeout is a between-bytes timeout, so a streamed judgement is only cut when
the model goes silent for the whole window. ``JUDGE_OPENAI_TIMEOUT_S`` is the OpenAI SDK's
httpx timeout — per socket read on a stream, the whole body otherwise — and stays 300 s: a
shorter proxy window fires first and arrives as an ``openai.InternalServerError`` (504),
retried once by the SDK (``max_retries`` 1) and then classified transient by the engine
(``runtime_invoke.is_upstream_transient`` matches the class name), so a lower client timeout
would gain nothing while a direct provider still needs the full window.
Used by the hub (``aws_clients.build_chat_model``) and the worker (``judge_model``); shipped
in the worker zip.
"""

from __future__ import annotations

from typing import Any

JUDGE_CLIENT_ATTEMPTS = 2
JUDGE_OPENAI_TIMEOUT_S = 300


def openai_stall_bound_s() -> int:
    """The longest a stalled OpenAI-compatible judge call holds its thread."""
    return JUDGE_CLIENT_ATTEMPTS * JUDGE_OPENAI_TIMEOUT_S


def openai_client_limits(timeout_s: float | None = None) -> dict[str, Any]:
    """The ``openai.AsyncOpenAI`` timeout / retry arguments of a judge (``timeout_s`` when a
    caller names its own, else ``JUDGE_OPENAI_TIMEOUT_S``)."""
    return {"timeout": timeout_s or JUDGE_OPENAI_TIMEOUT_S,
            "max_retries": JUDGE_CLIENT_ATTEMPTS - 1}


def limit_openai_client(model: Any) -> Any:
    """``model`` (a strands ``OpenAIModel``) with the judge limits in its client arguments;
    any other model unchanged."""
    client_args = getattr(model, "client_args", None)
    if isinstance(client_args, dict):
        client_args.update(openai_client_limits())
    return model
