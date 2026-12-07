# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Errors raised by the OpenAI-compatible model provider."""

from __future__ import annotations


class LLMError(RuntimeError):
    """Base of the provider's configuration and request errors.

    Call sites that promise their callers one error type catch this (together
    with :class:`LLMEmptyResponseError`) and convert it.
    """


class LLMConfigurationError(LLMError):
    """The provider is selected but not (or wrongly) configured, or its secret cannot be read."""


class LLMProviderError(LLMError):
    """A request to the OpenAI-compatible endpoint failed.

    The message holds the HTTP status, the provider's request id when it sent
    one, and a bounded excerpt of the provider's error text with anything that
    looks like a credential removed. It never holds the request.

    Attributes:
        status: HTTP status, or None for a transport failure (connect, timeout,
            a broken stream).
        retryable: Whether repeating the same request can succeed.
        detail: The sanitised excerpt of the provider's error text ("" when none).
        request_id: The provider's request id, when it sent one.
        retry_after: Seconds from a ``Retry-After`` header, when present.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retryable: bool = False,
        detail: str = "",
        request_id: str = "",
        retry_after: float | None = None,
    ) -> None:
        """Keep the status and whether the failure is transient."""
        super().__init__(message)
        self.status = status
        self.retryable = retryable
        self.detail = detail
        self.request_id = request_id
        self.retry_after = retry_after


class LLMIdleTimeoutError(LLMProviderError):
    """The endpoint sent no byte for the idle time-out.

    Usually the model is reasoning for longer than the gateway allows a
    connection to stay silent. Repeating the same request tends to end the same
    way and bills the reasoning tokens again, so it is retried at most once.

    Attributes:
        idle_s: The silence, in seconds, after which the client gave up.
    """

    def __init__(self, *, model: str, idle_s: float) -> None:
        """Say what happened and what usually causes it."""
        super().__init__(
            f"no byte from model {model} for {idle_s:.0f} s (idle time-out). For a chat model this usually "
            "means it is reasoning for longer than the gateway keeps a silent connection open: use smaller "
            "batches, a lower output budget or reasoning effort, or a faster model",
            retryable=True,
        )
        self.idle_s = idle_s


class LLMIncompleteStreamError(LLMProviderError):
    """The response stream ended without a ``finish_reason``.

    A proxy that cuts a stream cleanly looks exactly like this, so the text
    received so far is not an answer.
    """

    def __init__(self, *, model: str, text_chars: int) -> None:
        """Describe the cut without including any response text."""
        super().__init__(
            f"stream from model {model} ended without a finish_reason after {text_chars} characters "
            "(cut by a proxy or the provider); the answer is incomplete",
            retryable=True,
        )


class LLMEmptyResponseError(ValueError):
    """The model returned no visible answer.

    A reasoning model can spend its whole output budget thinking: ``content`` is
    then empty and ``finish_reason`` is ``length``. That is not an answer. It
    subclasses ``ValueError`` because that is what the callers of a chat client
    catch for a response without text.

    Attributes:
        finish_reason: The provider's ``finish_reason``.
        output_tokens: Completion tokens billed (reasoning included).
        max_tokens: The ``max_tokens`` that was sent.
        retryable: True; a larger output budget can succeed.
    """

    retryable = True

    def __init__(self, *, model: str, finish_reason: str, output_tokens: int, max_tokens: int) -> None:
        """Describe the empty answer without including any prompt or response text."""
        self.model = model
        self.finish_reason = finish_reason
        self.output_tokens = output_tokens
        self.max_tokens = max_tokens
        super().__init__(
            "model returned no visible answer: "
            f"model={model} finish_reason={finish_reason} output_tokens={output_tokens} max_tokens={max_tokens}"
        )
