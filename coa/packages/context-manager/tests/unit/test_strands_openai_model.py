# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The agentic NL-to-SQL loop on the OpenAI-compatible provider.

Two layers: the real Strands ``Agent`` running a tool-calling round trip over
HTTP against the local fake server (so the request and streaming formats are the
library's own), and the model ``SqlAgent`` builds.
"""

from __future__ import annotations

import importlib
import json
import sys
from typing import Any
from unittest.mock import MagicMock

import pytest
from coa_common.llm import LLMConfigurationError
from coa_common.llm.strands_model import build_strands_openai_model
from coa_llm_testing import FAKE_API_KEY, FakeChat, FakeOpenAIServer, use_fake_provider

from . import strands_fake
from . import test_agentic_strategy as base

pytestmark = pytest.mark.unit

_MODEL = "global.openai.gpt-6-sol"


@pytest.fixture
def real_strands() -> Any:
    strands_fake.uninstall_fake_strands()
    for name in ("strands", "strands.models"):
        if sys.modules.get(name, ...) is None:
            sys.modules.pop(name)
    return importlib.import_module("strands")


def _tool_then_answer(body: dict[str, Any]) -> FakeChat:
    """Turn 1 asks for the ``row_count`` tool; once its result is in the conversation, answer."""
    if any(message.get("role") == "tool" for message in body["messages"]):
        return FakeChat(content="There are 42 orders.", usage=(80, 9, 3))
    return FakeChat(
        content="",
        reasoning="I should count the rows first.",
        tool_calls=[{"id": "call_1", "name": "row_count", "arguments": json.dumps({"table": "orders"})}],
        finish_reason="tool_calls",
        usage=(60, 25, 12),
    )


async def test_real_strands_agent_tool_round_trip(real_strands):
    calls: list[str] = []

    @real_strands.tool
    def row_count(table: str) -> str:
        """Return the number of rows in a table.

        Args:
            table: The table name.
        """
        calls.append(table)
        return json.dumps({"row_count": 42})

    with FakeOpenAIServer(chat_handler=_tool_then_answer) as server:
        model = build_strands_openai_model(_MODEL, max_tokens=4096, settings=server.settings(), api_key=FAKE_API_KEY)
        agent = real_strands.Agent(model=model, tools=[row_count], system_prompt="You answer with SQL tools.")
        agent.callback_handler = lambda **kw: None
        result = await agent.invoke_async("How many orders are there?")

    assert calls == ["orders"]
    assert "42 orders" in str(result)

    first, second = (r.body for r in server.chat_requests())
    assert first["model"] == _MODEL
    assert first["stream"] is True  # Strands streams every turn
    assert first["stream_options"] == {"include_usage": True}
    assert first["max_tokens"] == 4096 + 4096  # the reasoning headroom
    assert [t["function"]["name"] for t in first["tools"]] == ["row_count"]
    assert first["messages"][0] == {"role": "system", "content": "You answer with SQL tools."}
    # Turn 2 carries the assistant tool call and the tool result back, in OpenAI format.
    roles = [m["role"] for m in second["messages"]]
    assert roles[-2:] == ["assistant", "tool"]
    assert second["messages"][-2]["tool_calls"][0]["function"]["name"] == "row_count"
    assert second["messages"][-1]["tool_call_id"] == "call_1"
    # The reasoning text of turn 1 is not replayed to the endpoint as answer text.
    assert "I should count the rows first." not in json.dumps(second["messages"])
    # No Bedrock- or Anthropic-specific fields.
    assert not {"toolConfig", "inferenceConfig", "anthropic_version", "thinking"} & set(first)

    usage = agent.event_loop_metrics.accumulated_usage
    assert usage["inputTokens"] == 140
    assert usage["outputTokens"] == 34


def test_model_name_is_required():
    with pytest.raises(LLMConfigurationError, match="no default model"):
        build_strands_openai_model("")


def test_builder_reads_the_key_from_the_secret_loader(real_strands, monkeypatch):
    with FakeOpenAIServer() as server:
        use_fake_provider(monkeypatch, server)
        model = build_strands_openai_model("gpt-oss-120b", max_tokens=100, temperature=0.0)
        assert model.client_args["base_url"] == server.base_url
    assert model.client_args["api_key"] == FAKE_API_KEY
    assert model.get_config()["model_id"] == "gpt-oss-120b"
    assert model.get_config()["params"] == {"max_tokens": 100 + 4096, "temperature": 0.0}


async def _run_sql_agent(monkeypatch, *, request_model: str | None) -> tuple[MagicMock, Any]:
    """Run AgenticStrategy with the fake Strands loop; return the builder mock and the agent."""
    sentinel = object()
    builder = MagicMock(return_value=sentinel)
    monkeypatch.setattr("coa_serve.agents.sql_agent.build_strands_openai_model", builder)
    scaffold = base.TestAgenticStrategy()
    vector, firewall, executor = scaffold._clients()
    strands_fake.install_fake_strands(base._solve)
    try:
        strategy = scaffold._build(firewall, executor, vector)
        ctx = base._ctx()
        ctx.model_id = request_model
        result = await strategy.resolve("how many orders", "ns1", ctx)
        assert result is not None
        return builder, strands_fake.last_agent
    finally:
        strands_fake.uninstall_fake_strands()


async def test_sql_agent_uses_the_openai_compatible_model(monkeypatch):
    monkeypatch.setenv("BEDROCK_MODEL_ID", _MODEL)
    builder, agent = await _run_sql_agent(monkeypatch, request_model="gpt-oss-120b")
    builder.assert_called_once_with("gpt-oss-120b", max_tokens=4096)
    assert agent.model is builder.return_value


async def test_sql_agent_falls_back_to_the_query_model_when_the_request_names_none(monkeypatch):
    monkeypatch.setenv("BEDROCK_MODEL_ID", _MODEL)
    builder, _agent = await _run_sql_agent(monkeypatch, request_model=None)
    builder.assert_called_once_with(_MODEL, max_tokens=4096)


async def test_sql_agent_model_build_failure_does_not_raise_out_of_run(monkeypatch):
    # A missing endpoint, model name or unreadable secret: run() reports an unavailable agent.
    from coa_common.llm import LLMConfigurationError
    from coa_serve.agents.sql_agent import SqlAgent

    monkeypatch.setattr(
        "coa_serve.agents.sql_agent.build_strands_openai_model",
        MagicMock(side_effect=LLMConfigurationError("cannot read the API key secret: Bearer sk-abcdef123456")),
    )
    strands_fake.install_fake_strands(base._solve)
    try:
        import structlog

        agent = SqlAgent(catalog=MagicMock(), authoring=MagicMock(), execution=MagicMock())
        with structlog.testing.capture_logs() as logs:
            outcome = await agent.run("how many orders", namespace="ns1")
    finally:
        strands_fake.uninstall_fake_strands()
    assert outcome.unavailable
    failed = [log for log in logs if log["event"] == "agentic_agent_failed"]
    assert failed[0]["error"] == "LLMConfigurationError"
    assert "sk-abcdef123456" not in failed[0]["message"]


def test_strands_sdk_retries_once_at_most(real_strands):
    with FakeOpenAIServer() as server:
        model = build_strands_openai_model("m", settings=server.settings(max_retries=4), api_key=FAKE_API_KEY)
    assert model.client_args["max_retries"] == 1
