# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""LLM client for document-based ontology extraction."""

from __future__ import annotations

from coa_common.bedrock_metrics import CostTracker
from coa_common.llm import LLMEmptyResponseError, LLMError
from coa_common.llm.openai_client import complete_text

# Wall-clock budget of one call (the call is streamed, so no shorter gateway limit applies).
_DEADLINE_S = 120.0


class LLMClient:
    """Calls the model gateway for text generation.

    The ``generate`` method is synchronous: the underlying HTTP call is
    blocking, and wrapping it in an ``async def`` would block whatever event
    loop awaits it without gaining any concurrency. Callers that need
    background execution should schedule the call via a thread pool or
    ``asyncio.to_thread``.

    NOTE: the ``generate`` cost-tracking seam is currently exercised only by the
    document/batch induction paths, which do not yet thread a CostTracker in —
    wiring those callers is tracked as a follow-up (document-path metering).
    """

    def __init__(
        self,
        model_id: str = "",
        region: str = "us-east-1",
        cost_tracker: CostTracker | None = None,
    ):
        """Configure the model and optional cost tracker.

        Args:
            model_id: Model name on the gateway, used for generation.
            region: Unused: the model gateway has no region.
            cost_tracker: Optional tracker that records token usage per generate call.
        """
        self.model_id = model_id
        self.region = region
        self._cost_tracker = cost_tracker

    def generate(self, prompt: str, system: str = "", max_tokens: int = 4096) -> str:
        """Generate text for the given prompt.

        Args:
            prompt: User prompt sent as the message content.
            system: Optional system prompt; omitted when empty.
            max_tokens: Maximum number of tokens to generate.

        Returns:
            The generated text from the model's response.

        Raises:
            RuntimeError: If the call fails or the answer is empty.
        """
        try:
            result = complete_text(
                model=self.model_id,
                prompt=prompt,
                system=system,
                max_tokens=max_tokens,
                deadline_s=_DEADLINE_S,
            )
        except (LLMError, LLMEmptyResponseError) as e:
            # LLMError covers provider failures and configuration failures (an
            # unreadable secret, a missing endpoint): all surface as the one error
            # type this method promises.
            raise RuntimeError(f"LLM call failed for model {self.model_id!r}: {e}") from e
        if self._cost_tracker is not None:
            self._cost_tracker.record("generate", self.model_id, result.input_tokens, result.output_tokens)
        return result.text
