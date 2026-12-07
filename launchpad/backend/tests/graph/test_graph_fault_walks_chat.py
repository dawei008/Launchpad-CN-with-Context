# ruff: noqa: F811  — pytest fixtures are imported by name from the world modules
"""Fault-injected walks over the CHAT SESSION graph (testing.md §6.9): the gated
producer, the `/v1` sync wrapper and StopRuntimeSession serve the recorded shapes mid-walk; the
SSE-level shapes (a partial frame, the worker's REJECTED JSON body) run through the real chain."""

from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from tests import accounts
from tests.graph import faults
from tests.graph._fault_axis import axis_params, run_axis_cell
from tests.graph.executor import GRAPHS
from tests.graph.fault_seams import ChatFaults, make_client_dict
from tests.graph.test_graph_chat_session import seams  # noqa: F401 — fixture by name
from tests.test_visibility import PEER, _active_agent, ada, admin, app, bob  # noqa: F401


@pytest.fixture
def make_world(app, admin, ada, bob, seams):
    clients, ada_id = make_client_dict(admin, ada, bob)
    producer, plane = seams

    def make() -> ChatFaults:
        tab = TestClient(app, client=PEER)
        tab.cookies = clients["ada"].cookies
        tag = uuid.uuid4().hex[:6]
        key = accounts.api_credential("ada", name=f"fault-v1-{tag}")
        agent_id = _active_agent(f"g-fchat-{tag}", created_by=ada_id)
        return ChatFaults(clients, agent_id, producer, plane, tab, key)

    return make


@pytest.mark.parametrize(("family", "seed"), faults.params())
def test_chat_session_fault_walk(make_world, family, seed):
    faults.run_fault_walk(make_world, ChatFaults, GRAPHS["chat_session"], family, seed)


@pytest.mark.parametrize(("edge_id", "shape"), axis_params(ChatFaults, "chat_session"))
def test_chat_session_refusal_seam_axis(make_world, edge_id, shape):
    run_axis_cell(make_world, "chat_session", edge_id, shape)


# ---------------------------------------------------------------------------
# the minimal sequences of the fault walks' findings, driven positively
# ---------------------------------------------------------------------------


def _open_session(world: ChatFaults) -> None:
    graph = GRAPHS["chat_session"]
    world.step(graph.edge("first_turn"))
    world.step(graph.edge("turn_completes"))


def test_v1_invoke_on_the_sdk_error_frame_is_the_runtime_error_envelope(make_world):
    """A /v1 sync invoke whose Runtime stream ends on the SDK terminal error frame answers
    the 502 envelope `agent.runtime_error` with `detail {error_type, transient}` (the frame's
    text stays in the log), nothing ledgered — the same frame Chat renders as its terminal
    `error` event. SdkStreamError never escapes as a bare 500."""
    world = make_world()
    try:
        _open_session(world)
        world.fault_step(GRAPHS["chat_session"].edge("v1_turn"),
                         faults.SHAPES["rt_frame_no_workload_token"], expected_dst="open")
    finally:
        world.close()


def test_transport_timeout_on_v1_invoke_is_the_timeout_envelope(make_world):
    """A botocore ReadTimeoutError on InvokeAgentRuntime: `/v1` answers 504
    `aws.timeout {error_type}` with the static message, nothing ledgered (api.md "Transport
    failures") — never a bare 500."""
    world = make_world()
    try:
        _open_session(world)
        world.fault_step(GRAPHS["chat_session"].edge("v1_turn"), faults.SHAPES["rt_read_timeout"],
                         expected_dst="open")
    finally:
        world.close()


def test_partial_frame_alone_ends_the_turn_on_error(make_world):
    """A truncated SSE data line that is the WHOLE response (the
    recorded 300-char cut of the agent template's error frame) ends the turn on `error`
    (MalformedFrame): the cut text never reads as the answer and no terminal `done`
    follows it."""
    world = make_world()
    try:
        out = world.fault_step(GRAPHS["chat_session"].edge("first_turn"),
                               faults.SHAPES["rt_partial_frame_only"], expected_dst="open")
        frames = world.post_frames[world.turn]
        texts = "".join(d.get("text", "") for k, _s, d in frames if k == "delta")
        assert frames[-1][0] == "error" and not texts.startswith('{"error"'), (
            "a malformed frame must never read as the reply", out.observation)
    finally:
        world.close()


def test_rejected_json_body_ends_the_turn_on_error(make_world):
    """A structured refusal body (`state: REJECTED`, `code`,
    `message` — the eval worker's ack shape, application/json) ends the turn on `error`
    (RuntimeRejected, `detail.code`): its free-form `message` is never rendered as the
    assistant's reply."""
    world = make_world()
    try:
        out = world.fault_step(GRAPHS["chat_session"].edge("first_turn"),
                               faults.SHAPES["rt_rejected_json_body"], expected_dst="open")
        frames = world.post_frames[world.turn]
        texts = "".join(d.get("text", "") for k, _s, d in frames if k == "delta")
        assert frames[-1][0] == "error" and "unknown job_type" not in texts, (
            "a REJECTED body must surface as an error, never as the answer", out.observation)
    finally:
        world.close()


def test_chat_error_event_carries_the_frames_error_type(make_world):
    """The chat `error` event for the
    SDK terminal error frame carries `detail.error_type`; §8.2 "Terminal `error` data" says
    so (and that the frame's text is not in it)."""
    world = make_world()
    try:
        world.fault_step(GRAPHS["chat_session"].edge("first_turn"),
                         faults.SHAPES["runtime_bedrock_5xx_frame"], expected_dst="open")
        frames = world.post_frames[world.turn]
        assert frames[-1][0] == "error" and frames[-1][2].get("detail", {}).get("error_type"), (
            frames[-1][2])
    finally:
        world.close()
