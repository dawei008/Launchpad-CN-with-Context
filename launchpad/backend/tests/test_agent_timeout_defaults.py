"""Ordinary creation defaults must agree without rewriting explicit execution budgets."""

import pytest

from app.schemas.agent import DEFAULT_TIMEOUT_SECONDS, AgentSpec


def test_ordinary_creation_uses_the_one_default():
    spec = AgentSpec(name="ordinary-agent", method="harness", system_prompt="Be helpful.")
    assert spec.timeout_seconds == DEFAULT_TIMEOUT_SECONDS == 3600



@pytest.mark.parametrize("budget", [30, 300, 900, 1200])
def test_explicit_budgets_are_kept(budget):
    spec = AgentSpec(
        name="ordinary-agent", method="harness", system_prompt="Be helpful.",
        timeout_seconds=budget,
    )
    assert spec.timeout_seconds == budget
