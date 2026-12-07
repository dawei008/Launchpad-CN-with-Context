"""The preset catalogue: every preset is a template rendered into a bare
`zip_runtime` Runtime. The evaluation worker is the only one the product ships."""

import dataclasses
import inspect

import pytest

from app.system_agents import presets, service
from app.system_agents.presets import EVAL_WORKER, PRESETS, SystemPreset


def test_the_catalogue_is_the_evaluation_worker():
    assert list(PRESETS) == [EVAL_WORKER.key] == ["eval-worker"]
    assert presets.RESERVED_AGENT_NAMES == {EVAL_WORKER.name}
    assert EVAL_WORKER.method == presets.METHOD == "zip_runtime"
    assert EVAL_WORKER.template == "eval_worker"
    assert EVAL_WORKER.lifecycle == {"idleRuntimeSessionTimeout": 300, "maxLifetime": 28800}
    assert EVAL_WORKER.extra_iam is not None
    assert EVAL_WORKER.name.startswith(EVAL_WORKER.base_name + "-")  # the EnvName suffix


def test_a_preset_declares_its_template_and_its_limits_and_nothing_else():
    """A preset carries no Skill bundle of its own, no Harness tool patterns, no output
    ceiling, no model pin of its own and no per-preset method."""
    fields = {f.name for f in dataclasses.fields(SystemPreset)}
    assert fields == {"key", "name", "label", "description", "version", "template",
                      "system_prompt", "max_iterations", "timeout_seconds", "lifecycle",
                      "base_name", "extra_iam"}


def test_build_spec_takes_the_preset_and_nothing_else():
    assert list(inspect.signature(presets.build_spec).parameters) == ["preset"]
    spec = presets.build_spec(EVAL_WORKER)
    assert spec.method == "zip_runtime" and spec.name == EVAL_WORKER.name
    assert spec.skills == [] and spec.tools == [] and spec.allowed_tools is None
    assert spec.knowledge_bases == [] and spec.max_tokens is None
    assert spec.memory.short_term is False and spec.memory.long_term is False
    assert spec.model_id == EVAL_WORKER.resolved_model_id()  # the agent_default role
    assert (spec.system_prompt, spec.max_iterations, spec.timeout_seconds) == (
        EVAL_WORKER.system_prompt, 1, 900)


def test_an_unknown_template_is_refused_not_guessed():
    other = dataclasses.replace(EVAL_WORKER, key="other", template="something_else")
    with pytest.raises(ValueError, match="unknown template"):
        presets.template_release(other)
    assert presets.template_env(other) == {}


def test_install_and_status_take_the_method_from_the_preset():
    """`install_preset` builds the Agent row from the preset and the status projects it —
    the method literal is written in one place (`presets.METHOD`)."""
    source = inspect.getsource(service.install_preset)
    assert "method=preset.method" in source and 'method="' not in source
    status_source = inspect.getsource(service.preset_status)
    assert '"method": preset.method' in status_source
