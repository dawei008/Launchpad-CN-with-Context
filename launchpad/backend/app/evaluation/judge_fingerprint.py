"""The judge fingerprint — the half of a calibration the CODE decides.

A digest of every LLM builtin judge's prompts as :func:`evaluators.build` constructs them
(the same texts ``tests/evaluation/test_global_templates.PINNED`` pins one by one) and the
judge temperature. A change to either — a template under ``global_templates``, a
strands-evals bump — changes the fingerprint, and ``make verify`` then asks for a
calibration recorded at the new one (``tests/evaluation/test_judge_calibration_gate.py``).

The judge MODEL is not in the digest and no model id is named here: nothing is built in, a
model is data an administrator registers, and which one judges is the environment's `judge`
model role. A calibration is therefore recorded per (fingerprint, model) —
``judge_calibration`` holds the index of the recorded ones and answers, for a model id,
whether the prompts of this build were calibrated with it.

Hub side only (not in the eval worker zip): the gate, the model roles and the workbench
read it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import AsyncGenerator
from typing import Any

from strands.models import Model

from app.evaluation.judge_budget import JUDGE_TEMPERATURE
from app.services.strands_eval import evaluators

# The digest's layout. A record made under layout 1, which also hashed two judge
# model ids, says so in the index (`recorded_fingerprint`).
SCHEME = 2
# A report vouches for a fingerprint only when it judged the full pair set this many times
MIN_REPORT_REPS = 3
PROMPT_ATTRS = ("system_prompt", "reference_system_prompt", "assertion_system_prompt", "rubric")


class _PromptOnly(Model):
    """A model that is never called: :func:`evaluators.build` needs one to construct a judge."""

    def update_config(self, **model_config: Any) -> None:  # pragma: no cover - never called
        raise NotImplementedError

    def get_config(self) -> dict[str, Any]:  # pragma: no cover - never called
        return {}

    async def structured_output(self, output_model: Any, prompt: Any, system_prompt: Any = None,
                                **kwargs: Any) -> AsyncGenerator[Any, None]:  # pragma: no cover
        raise NotImplementedError
        yield

    async def stream(self, messages: Any, tool_specs: Any = None, system_prompt: Any = None,
                     **kwargs: Any) -> AsyncGenerator[Any, None]:  # pragma: no cover
        raise NotImplementedError
        yield


def judge_prompts() -> dict[str, dict[str, str]]:
    """``{evaluator_id: {attr: text}}`` of every LLM builtin judge as built."""
    model = _PromptOnly()
    out: dict[str, dict[str, str]] = {}
    for evaluator_id in sorted(evaluators.BUILTIN_LEVELS):
        built = evaluators.build({"id": evaluator_id}, model)
        out[evaluator_id] = {attr: getattr(built, attr) for attr in PROMPT_ATTRS
                             if isinstance(getattr(built, attr, None), str)
                             and getattr(built, attr)}
    return out


def fingerprint_inputs() -> dict[str, Any]:
    """Everything the fingerprint covers, in a JSON-stable shape."""
    return {
        "scheme": SCHEME,
        "prompts": judge_prompts(),
        "judge_temperature": JUDGE_TEMPERATURE,
    }


def fingerprint() -> str:
    """16 hex characters of sha256 over :func:`fingerprint_inputs`."""
    blob = json.dumps(fingerprint_inputs(), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]
