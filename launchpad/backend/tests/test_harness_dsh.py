"""The DeepSeek Harness template of the Harness method (`harness_template: deepseek`).

One file per seam: the spec field and its refusals, the bundle (three extra files, one
grafted block, the SDK pin, no attachment contract), the re-publish immutability, the
loopback MCP bridge (protocol + per-session bearer) and the engine driving a scripted dsh
runtime (frames, traces' inputs, memory, the lost-tool-call nudge, the session-log mirror).
The real runtime is exercised live (docs/cn/interfaces/harness-template.md), never here.
"""

import asyncio
import dataclasses
import importlib
import json
import sys
import types
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.deployer import harness_dsh, harness_local
from app.schemas import model_catalog
from app.schemas.agent import DEFAULT_HARNESS_TEMPLATE, HARNESS_TEMPLATES, AgentSpec
from app.services.workspace import WorkspaceContext
from app.templates.attachment_support import ATTACHMENT_MARKER

LITELLM_MODEL = "litellm.deepseek-v3.2"
WS = WorkspaceContext(account_id="111122223333", region="cn-northwest-1", resources={
    "gateway_url": "https://gw.example/mcp", "gateway_id": "gw-1", "artifacts_bucket": "b"})


@pytest.fixture(autouse=True)
def litellm_model():
    """A LiteLLM (OpenAI-compatible) chat row in the catalog for the test."""
    base = model_catalog.current()
    template = next(r for r in base.models.values() if r.kind == model_catalog.MODEL_KIND_CHAT)
    row = dataclasses.replace(
        template, model_id=LITELLM_MODEL, provider="litellm",
        provider_kind=model_catalog.PROVIDER_OPENAI_COMPATIBLE, api_model_name="deepseek-v3.2",
        base_url="https://litellm.example/v1", credential_provider="launchpad-litellm",
        default=False)
    model_catalog.publish(model_catalog.extended(base, models={row.model_id: row}))
    yield row
    model_catalog.reset()


def _spec(**extra):
    return AgentSpec(**{"name": "dsh-template-agent", "method": "harness",
                        "harness_template": "deepseek", "model_id": LITELLM_MODEL,
                        "system_prompt": "You are a helpdesk agent.", **extra})


# ── the spec field ────────────────────────────────────────────────────────────────────────


def test_every_stored_spec_reads_back_as_the_self_built_harness():
    assert HARNESS_TEMPLATES == ("launchpad", "deepseek")
    spec = AgentSpec(name="plain-harness-agent", method="harness", system_prompt="x")
    assert spec.harness_template == DEFAULT_HARNESS_TEMPLATE == "launchpad"
    # a non-harness method carries the default and nothing else
    assert AgentSpec(name="plain-zip-agent", method="zip_runtime",
                     system_prompt="x").harness_template == "launchpad"


@pytest.mark.parametrize("extra, needle", [
    ({"method": "zip_runtime"}, "harness method only"),
])
def test_the_deepseek_template_is_refused_where_its_runtime_cannot_run(extra, needle):
    with pytest.raises(ValidationError) as exc:
        _spec(**extra)
    assert needle in str(exc.value)


# ── the bundle ────────────────────────────────────────────────────────────────────────────


def test_the_bundle_adds_three_files_one_block_and_the_sdk_pin():
    spec = _spec(memory={"short_term": True, "long_term": True},
                 knowledge_bases=[{"kb_id": "KB1", "name": "kb"}],
                 tools=[{"type": "gateway", "name": "launchpad-gw"}],
                 skills=["s3://bucket/skills/demo-1/"], timeout_seconds=300)
    bundle = harness_local.render_harness_bundle(spec, WS, principal_carrier=True)
    plain = harness_local.render_harness_bundle(
        spec.model_copy(update={"harness_template": "launchpad"}), WS, principal_carrier=True)
    # exactly the three engine files on top of the self-built Harness tree
    assert set(bundle.files) - set(plain.files) == set(harness_dsh.ENGINE_FILES)
    assert bundle.files["launchpad_dsh_engine.py"] == (
        harness_dsh.TEMPLATE_DIR / "engine.py.tmpl").read_text(encoding="utf-8")
    # every shared module is byte for byte the self-built Harness's
    for rel in set(plain.files) - {"main.py"}:
        assert bundle.files[rel] == plain.files[rel], rel
    assert bundle.requirements == plain.requirements + harness_dsh.DSH_REQUIREMENTS
    assert harness_dsh.DSH_REQUIREMENTS == [f"deepseek-harness-sdk=={harness_dsh.DSH_SDK_VERSION}"]
    assert f'DSH_SDK_VERSION = "{harness_dsh.DSH_SDK_VERSION}"' in bundle.files[
        "launchpad_dsh_engine.py"]
    assert bundle.notes["engine"].startswith("DeepSeek Harness")
    assert "dsh skill directories" in bundle.notes["skills"]

    main = bundle.files["main.py"]
    block = main[main.index(harness_dsh.ENGINE_START):main.index(harness_dsh.ENGINE_END)]
    # the block sits before the entrypoint and redefines the turn the entrypoint calls
    assert main.index(harness_dsh.ENGINE_END) < main.rindex("@app.entrypoint")
    assert main.count("async def _launchpad_invoke_unscoped(") == 2
    assert "agent_name='dsh-template-agent'" in block
    assert "skill_sources=['s3://bucket/skills/demo-1/']" in block
    assert "timeout_seconds=300" in block
    for handed in ("tools=tools", "system_prompt=resolve_system_prompt",
                   "tool_descriptions=_launchpad_tool_descriptions", "recall=recall_context",
                   "memory_hooks=make_memory_hooks", "resolve_skills=resolve_s3_skills"):
        assert handed in block, handed
    # the principal carrier still wraps the (now DeepSeek) turn
    assert "launchpad_principal_turn(" in main[main.rindex("@app.entrypoint"):]
    compile(main, "main.py", "exec")


def test_the_overlay_keeps_the_file_tools_usable_in_the_workspace_write_sandbox():
    """Under `read-only` dsh's write / edit tools are offered to the model and fail every
    call; the overlay runs them in the workspace-write sandbox, with nothing to approve."""
    overlay = harness_dsh.engine_files()["launchpad_dsh_overlay.yml"]
    policy = overlay[overlay.index("- id: sandbox-policy"):overlay.index("- id: approval")]
    assert "mode: workspace-write" in policy and "read-only" not in policy
    assert "workspaceRoot: !!js process.cwd()" in policy
    approval = overlay[overlay.index("- id: approval"):overlay.index("- id: permission")]
    assert "policy: never" in approval
    assert "- id: tool-fs\n" not in overlay  # the file-tool row itself is not disabled


def test_the_deepseek_turn_takes_text_only_so_no_attachment_contract_is_packaged():
    main = harness_local.render_harness_bundle(_spec(), WS).files["main.py"]
    assert ATTACHMENT_MARKER not in main
    plain = harness_local.render_harness_bundle(
        _spec().model_copy(update={"harness_template": "launchpad"}), WS).files["main.py"]
    assert ATTACHMENT_MARKER in plain


def test_the_self_built_harness_bundle_is_untouched_by_the_template():
    spec = AgentSpec(name="plain-harness-agent", method="harness", system_prompt="x")
    bundle = harness_local.render_harness_bundle(spec, WS)
    assert not set(bundle.files) & set(harness_dsh.ENGINE_FILES)
    assert harness_dsh.ENGINE_START not in bundle.files["main.py"]
    assert not any(r.startswith("deepseek-harness") for r in bundle.requirements)


def test_the_graft_is_idempotent_and_refuses_a_main_it_does_not_recognise():
    main = harness_local.render_harness_bundle(_spec(), WS).files["main.py"]
    assert harness_dsh.graft_engine(main, _spec()) == main
    with pytest.raises(harness_dsh.DshGraftError, match="resolve_system_prompt"):
        harness_dsh.graft_engine("print('nothing the engine needs')\n", _spec())
    plain = harness_local.render_harness_bundle(
        _spec().model_copy(update={"harness_template": "launchpad"}), WS).files["main.py"]
    with pytest.raises(harness_dsh.DshGraftError, match="@app.entrypoint"):
        harness_dsh.graft_engine(plain.replace("@app.entrypoint", "@app.other"), _spec())


def test_without_the_principal_carrier_the_strands_entrypoint_is_replaced():
    """The carrier is a platform switch: off, the rendered entrypoint IS the Strands loop —
    it loses its decorator and a new entrypoint drives the DeepSeek turn."""
    main = harness_local.render_harness_bundle(_spec(), WS, principal_carrier=False).files[
        "main.py"]
    assert main.count("@app.entrypoint") == 1
    assert "async def _launchpad_strands_invoke(payload, context):" in main
    tail = main[main.index(harness_dsh.ENGINE_END):]
    assert tail.index("@app.entrypoint") < tail.index('if __name__ == "__main__":')
    assert "_launchpad_invoke_unscoped(payload, context)" in tail
    assert main.count("async def _launchpad_invoke_unscoped(") == 1
    compile(main, "main.py", "exec")
    carrier = harness_local.render_harness_bundle(_spec(), WS, principal_carrier=True).files[
        "main.py"]
    assert carrier.count("@app.entrypoint") == 1
    assert "_launchpad_strands_invoke" not in carrier


# ── re-publish: the template is fixed at creation ─────────────────────────────────────────


def test_redeploy_rejects_a_template_change(client):
    """Like the method, the template is the agent's identity: a re-publish that names another
    one is refused before anything is rendered (clone to a new agent instead)."""
    from app.core.db import SessionLocal
    from app.models.ledger import Agent

    body = {"name": "dsh-immutable-agent", "method": "harness", "system_prompt": "x"}
    agent_id = client.post("/api/agents", json=body).json()["agent"]["id"]
    db = SessionLocal()
    row = db.get(Agent, agent_id)
    row.status = "active"
    # the stored agent is a DeepSeek Harness one; the re-publish asks for the default
    row.spec = {**row.spec, "harness_template": "deepseek"}
    db.commit()
    db.close()
    res = client.post(f"/api/agents/{agent_id}/redeploy", json=body)
    assert res.status_code == 400, res.text
    assert res.json()["code"] == "agent.redeploy_immutable"
    assert res.json()["detail"]["harness_template"] == "deepseek"


def test_the_shipped_bridge_states_its_origin_in_one_sentence():
    """The module docstring ships in the agent's package: it says where the bridge came
    from and names no file outside this tree."""
    bridge = harness_dsh.engine_files()["launchpad_dsh_bridge.py"]
    assert bridge.count(
        "\nPorted from an MCP bridge the author wrote for another harness adapter.\n") == 1
    assert "mcp_bridge.py" not in bridge


# ── the engine and the bridge, loaded the way the bundle ships them ───────────────────────


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """`launchpad_dsh_engine` + `launchpad_dsh_bridge` imported from a bundle-like directory."""
    for name, text in harness_dsh.engine_files().items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("LAUNCHPAD_DSH_ROOT", str(tmp_path / "root"))
    for name in ("launchpad_dsh_engine", "launchpad_dsh_bridge", "launchpad_memory"):
        sys.modules.pop(name, None)
    module = importlib.import_module("launchpad_dsh_engine")
    yield module
    module.bridge.shutdown()
    for name in ("launchpad_dsh_engine", "launchpad_dsh_bridge", "deepseek_harness",
                 "launchpad_memory"):
        sys.modules.pop(name, None)


def test_dsml_fragments_are_stripped_and_a_dangling_marker_is_detected(engine):
    leaked = "我将查询订单。\n\n<｜DSML｜function_calls"
    assert engine.strip_dsml(leaked) == "我将查询订单。"
    assert engine.ends_in_dsml(leaked) and not engine.ends_in_dsml("普通回答")
    assert engine.strip_dsml("a ｜DSML｜invoke b") == "a  b"
    assert engine.strip_dsml("没有标记") == "没有标记"


def test_string_arguments_become_the_scalar_the_schema_asks_for(engine):
    """A model may write `"maxResults": "10"` for an `anyOf [integer, null]` parameter
    (deepseek-v3.2 does); the Gateway refuses the type and the model retries without the
    limit. The bridge converts a top-level string only where the property does not accept
    a string."""
    schema = {"type": "object", "properties": {
        "maxResults": {"anyOf": [{"type": "integer"}, {"type": "null"}], "default": None},
        "minScore": {"type": "number"}, "execute": {"type": ["boolean", "null"]},
        "query": {"type": "string"}, "code": {"anyOf": [{"type": "string"}, {"type": "integer"}]},
        "tags": {"type": "array", "items": {"type": "string"}}, "free": {}}}
    out = engine.coerce_arguments(schema, {
        "maxResults": "10", "minScore": " 0.5 ", "execute": "TRUE", "query": "42", "code": "7",
        "tags": "a,b", "free": "1", "unknown": "3"})
    assert out == {"maxResults": 10, "minScore": 0.5, "execute": True, "query": "42",
                   "code": "7", "tags": "a,b", "free": "1", "unknown": "3"}
    assert type(out["maxResults"]) is int and type(out["minScore"]) is float
    # not a clean scalar: left for the target's own validation
    dirty = {"maxResults": "ten", "minScore": "1e", "execute": "yes"}
    assert engine.coerce_arguments(schema, dirty) == dirty
    assert engine.coerce_arguments(schema, {"maxResults": "null"}) == {"maxResults": None}
    assert engine.coerce_arguments(schema, {"maxResults": 5, "execute": False}) == {
        "maxResults": 5, "execute": False}
    for odd in (None, [], "x"):
        assert engine.coerce_arguments(schema, odd) == odd
    assert engine.coerce_arguments(None, {"a": "1"}) == {"a": "1"}


def test_the_bridge_coerces_arguments_before_it_calls_the_tool(engine, monkeypatch):
    seen = {}
    monkeypatch.setattr(engine, "call_strands_tool",
                        lambda tool, name, args: seen.update(name=name, args=args) or ("ok", False))
    tool = types.SimpleNamespace(tool_spec={"description": "d", "inputSchema": {"json": {
        "type": "object", "properties": {"maxResults": {"anyOf": [{"type": "integer"},
                                                                  {"type": "null"}]}}}}})
    served, _names = engine.bridge_tools({"launchpad_gw_coa___describe_schema": tool}, {})
    assert served[0].call({"maxResults": "10"}) == ("ok", False)
    assert seen == {"name": "launchpad_gw_coa___describe_schema", "args": {"maxResults": 10}}


def test_tool_names_round_trip_and_long_names_get_a_stable_alias(engine):
    assert engine.bridge_name("kb_search") == "kb_search"
    long = "launchpad_gw_" + "tickets___create_incident_ticket_with_a_very_long_name"
    alias = engine.bridge_name(long)
    assert alias != long and len(engine.TOOL_PREFIX + alias) <= 64
    assert engine.bridge_name(long) == alias  # stable
    assert engine.bridge_name("odd.name/x") != "odd.name/x"
    names = {alias: long}
    assert engine.platform_tool_name(f"mcp__launchpad__{alias}", names) == long
    assert engine.platform_tool_name("mcp__launchpad__kb_search", {}) == "kb_search"
    assert engine.platform_tool_name("skill", names) == "skill"


def test_the_persona_neutralises_template_braces_and_is_bounded(engine):
    assert engine.persona("Use {{tools}} now") == "Use { {tools} } now"
    assert len(engine.persona("好" * 100_000).encode("utf-8")) <= engine.SYSTEM_PROMPT_MAX_BYTES


def test_tool_result_summaries_are_bounded_and_redacted(engine):
    assert engine.bounded("api_key=abc123 rest", 100) == "api_key=[redacted] rest"
    cut = engine.bounded("x" * 400, 256)
    assert cut.startswith("x" * 256) and cut.endswith("[+144 chars]")
    assert engine.result_text({"status": "error", "content": [
        {"text": "boom"}, {"json": {"a": 1}}, {"image": {}}]}) == ('boom\n{"a": 1}\n[image]', True)


def _rpc(url, bearer, method, params=None, rid=1):
    body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if rid is not None:
        body["id"] = rid
    request = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {bearer}"})
    with urllib.request.urlopen(request, timeout=10) as response:
        raw = response.read()
        return response.status, (json.loads(raw) if raw.strip() else None)


def test_the_bridge_speaks_mcp_and_checks_a_per_session_bearer(engine):
    bridge = engine.bridge
    calls = []

    def lookup(args):
        calls.append(args)
        return json.dumps({"status": "SHIPPED"}), False

    def boom(_args):
        raise RuntimeError("upstream down")

    url, bearer = bridge.register("session-a", [
        bridge.BridgeTool("lookup_order", "Look up an order.",
                          {"type": "object", "properties": {"id": {"type": "string"}}}, lookup),
        bridge.BridgeTool("broken", "Always fails.", {}, boom),
    ])
    assert url.startswith("http://127.0.0.1:") and url.endswith("/sessions/session-a/mcp")
    status, body = _rpc(url, bearer, "initialize", {"protocolVersion": "2025-03-26"})
    assert status == 200 and body["result"]["capabilities"] == {"tools": {}}
    assert _rpc(url, bearer, "notifications/initialized", rid=None) == (202, None)
    _, listed = _rpc(url, bearer, "tools/list")
    assert [t["name"] for t in listed["result"]["tools"]] == ["lookup_order", "broken"]
    _, called = _rpc(url, bearer, "tools/call", {"name": "lookup_order", "arguments": {"id": "A1"}})
    assert called["result"] == {"content": [{"type": "text", "text": '{"status": "SHIPPED"}'}],
                                "isError": False}
    assert calls == [{"id": "A1"}]
    # a tool that raises is an error RESULT the model can read, never a transport failure
    _, failed = _rpc(url, bearer, "tools/call", {"name": "broken", "arguments": {}})
    assert failed["result"]["isError"] is True and "upstream down" in failed["result"][
        "content"][0]["text"]
    _, unknown = _rpc(url, bearer, "tools/call", {"name": "nope", "arguments": {}})
    assert unknown["result"]["isError"] is True
    # wrong bearer, another session's path, a GET
    for bad_url, bad_bearer, code in ((url, "wrong", 401),
                                      (url.replace("session-a", "session-b"), bearer, 404)):
        with pytest.raises(urllib.error.HTTPError) as exc:
            _rpc(bad_url, bad_bearer, "tools/list")
        assert exc.value.code == code
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(url, timeout=10)
    assert exc.value.code == 405
    # a second session has its own bearer; unregistering ends the first
    _url_b, bearer_b = bridge.register("session-b", [])
    assert bearer_b != bearer
    bridge.unregister("session-a")
    with pytest.raises(urllib.error.HTTPError) as exc:
        _rpc(url, bearer, "tools/list")
    assert exc.value.code == 404
    with pytest.raises(ValueError):
        bridge.register("bad/id", [])


# ── a scripted dsh runtime ────────────────────────────────────────────────────────────────


def _assistant(text, calls=(), stop="stop", usage=(100, 20)):
    content = [{"type": "text", "text": text}] if text else []
    content += [{"type": "tool-call", "id": cid, "name": name, "arguments": json.dumps(args)}
                for cid, name, args in calls]
    return {"type": "assistant/message", "data": {
        "message": {"role": "assistant", "content": content, "source": {
            "replayState": {"response": {"stopReason": stop}}}},
        "usage": {"inputTokens": usage[0], "outputTokens": usage[1],
                  "totalTokens": sum(usage)}}}


def _tool_call(cid, name, args):
    return {"type": "tool/call", "data": {"callId": cid, "name": name,
                                          "arguments": json.dumps(args)}}


def _tool_result(cid, text, error=False):
    return {"type": "tool/result", "data": {"message": {
        "toolCallId": cid, "isError": error, "content": [{"type": "text", "text": text}]}}}


class FakeRuntime:
    """Stands in for the `deepseek_harness` package: `script` is one list of events per
    `session.run`; every constructed harness and every prompt is recorded."""

    def __init__(self, script):
        self.script = [list(turn) for turn in script]
        self.harnesses, self.prompts, self.opened = [], [], []
        owner = self

        class Session:
            def __init__(self, sid):
                self.sid = sid

            def run(self, text, on_notification=None):
                owner.prompts.append(text)
                events = owner.script.pop(0)
                finish = "completed"
                for event in events:
                    if event.get("type") == "turn/end":
                        finish = event["data"]["reason"]["kind"]
                    on_notification(types.SimpleNamespace(
                        method="session.event", payload={"sessionId": self.sid, "event": event}))
                return types.SimpleNamespace(finish_reason=finish, final_response="")

        class DeepSeekHarness:
            def __init__(self, **config):
                self.config, self.closed = config, False
                owner.harnesses.append(self)

            def start(self):
                Path(self.config["env"]["LAUNCHPAD_DSH_SESSION_ROOT"]).mkdir(
                    parents=True, exist_ok=True)

            def start_session(self, sid):
                owner.opened.append(("start", sid))
                log = Path(self.config["env"]["LAUNCHPAD_DSH_SESSION_ROOT"]) / "ws" / sid
                log.mkdir(parents=True, exist_ok=True)
                (log / "session.v4.jsonl").write_text("log\n", encoding="utf-8")
                (log / "session.lock").write_text("", encoding="utf-8")
                return Session(sid)

            def resume_session(self, sid):
                owner.opened.append(("resume", sid))
                return Session(sid)

            def close(self):
                self.closed = True

        self.module = types.SimpleNamespace(DeepSeekHarness=DeepSeekHarness)


def _deps(engine, **extra):
    recorded = []

    class Hook:
        def __init__(self, actor, session):
            self.actor, self.session = actor, session

        def _after_invocation(self, event):
            recorded.append((self.actor, self.session,
                             event.agent.messages[0]["content"][0]["text"], event.result))

    class Tool:
        def __init__(self, name):
            self.tool_spec = {"name": name, "description": f"{name} tool",
                              "inputSchema": {"json": {"type": "object", "properties": {}}}}

    deps = engine.EngineDeps(
        agent_name="dsh-agent", tools=[],
        model=lambda: engine.ModelRoute(LITELLM_MODEL, "deepseek-v3.2",
                                        "https://litellm.example/v1", "sk-test", 4096),
        system_prompt=lambda: "You are {{name}}.",
        tool_descriptions=lambda: {"kb_search": "Search the KB."},
        recall=lambda actor, query: "", recall_query=lambda prompt: "",
        memory_hooks=lambda actor, session: [Hook(actor, session)],
        timeout_seconds=30,
    )
    for key, value in extra.items():
        setattr(deps, key, value)
    engine._TOOL_TABLE = {"kb_search": Tool("kb_search")}
    return deps, recorded


SESSION = "session-000000000000000000000000000001"
DONE = {"type": "turn/end", "data": {"reason": {"kind": "completed"}}}


def _turn(engine, deps, prompt, session=SESSION):
    async def run():
        return [frame async for frame in engine.invoke(
            {"prompt": prompt, "actor_id": "agent1__alice"},
            types.SimpleNamespace(session_id=session), deps)]

    return asyncio.run(run())


def test_a_turn_maps_dsh_events_to_console_frames_and_records_memory(engine, monkeypatch):
    runtime = FakeRuntime([[
        {"type": "step/start", "data": {}},
        _assistant("我来查一下。\n\n<｜DSML｜function_calls",
                   calls=[("c1", "mcp__launchpad__kb_search", {"query": "VPN 809"})],
                   stop="toolUse"),
        _tool_call("c1", "mcp__launchpad__kb_search", {"query": "VPN 809"}),
        _tool_result("c1", "password=hunter2 enable UDP 4500"),
        {"type": "step/start", "data": {}},
        _assistant("启用 UDP 4500 即可。"),
        DONE,
    ]])
    monkeypatch.setitem(sys.modules, "deepseek_harness", runtime.module)
    deps, recorded = _deps(engine, recall=lambda actor, query: "User prefers WeChat Work.")
    frames = _turn(engine, deps, "VPN 809 怎么办？")
    assert frames == [
        {"event": "delta", "text": "我来查一下。"},
        {"event": "tool", "name": "kb_search", "id": "c1"},
        {"event": "tool_input", "id": "c1", "name": "kb_search", "input": '{"query": "VPN 809"}'},
        {"event": "tool_result", "id": "c1", "name": "kb_search", "status": "success",
         "summary": "password=[redacted] enable UDP 4500"},
        {"event": "delta", "text": "\n\n启用 UDP 4500 即可。"},
    ]
    # recall rides in the turn's input; memory records the ORIGINAL question and the answer
    assert runtime.prompts == [
        "<known_user_context>\nUser prefers WeChat Work.\n</known_user_context>\n\n"
        "VPN 809 怎么办？"]
    assert recorded == [("agent1__alice", SESSION, "VPN 809 怎么办？", "启用 UDP 4500 即可。")]
    # the runtime got the model route, the neutralised prompt and the bridge — in its env only
    (harness,) = runtime.harnesses
    env = harness.config["env"]
    assert harness.config["provider"] == "launchpad" and harness.config["model"] == "deepseek-v3.2"
    assert env["LAUNCHPAD_DSH_MODEL_BASE_URL"] == "https://litellm.example/v1"
    assert env["LAUNCHPAD_DSH_MODEL_API_KEY"] == "sk-test"
    assert env["LAUNCHPAD_DSH_SYSTEM_PROMPT"] == "You are { {name} }."
    assert env["LAUNCHPAD_DSH_MCP_URL"].startswith("http://127.0.0.1:")
    assert env["DSH_TELEMETRY_MODE"] == "OFF"
    assert harness.config["patches"] == (str(engine.OVERLAY),) and engine.OVERLAY.is_file()
    assert runtime.opened == [("start", SESSION)]
    # the bridge serves the platform tool under its own name with the overridden description
    _, listed = _rpc(env["LAUNCHPAD_DSH_MCP_URL"], env["LAUNCHPAD_DSH_MCP_TOKEN"], "tools/list")
    assert listed["result"]["tools"] == [{
        "name": "kb_search", "description": "Search the KB.",
        "inputSchema": {"type": "object", "properties": {}}}]


def test_the_second_turn_reuses_the_runtime_and_a_new_prompt_restarts_it_with_resume(
        engine, monkeypatch):
    runtime = FakeRuntime([[_assistant("一"), DONE], [_assistant("二"), DONE],
                           [_assistant("三"), DONE]])
    monkeypatch.setitem(sys.modules, "deepseek_harness", runtime.module)
    prompt = {"value": "prompt A"}
    deps, recorded = _deps(engine, system_prompt=lambda: prompt["value"])
    _turn(engine, deps, "q1")
    _turn(engine, deps, "q2")
    assert len(runtime.harnesses) == 1
    # a config bundle routed another prompt: a new lifetime on the SAME session id, resumed
    prompt["value"] = "prompt B"
    _turn(engine, deps, "q3")
    first, second = runtime.harnesses
    assert first.closed and second.config["env"]["LAUNCHPAD_DSH_SYSTEM_PROMPT"] == "prompt B"
    assert runtime.opened == [("start", SESSION), ("resume", SESSION)]
    assert [r[3] for r in recorded] == ["一", "二", "三"]


def test_a_lost_tool_call_is_nudged_once_in_the_same_session(engine, monkeypatch):
    runtime = FakeRuntime([
        [_assistant("我将调用工具。\n\n<｜DSML｜function_calls"), DONE],  # announced, no call
        [_assistant("", calls=[("c9", "mcp__launchpad__kb_search", {"query": "x"})],
                    stop="toolUse"),
         _tool_call("c9", "mcp__launchpad__kb_search", {"query": "x"}),
         _tool_result("c9", "found"), _assistant("答案是 42。"), DONE],
    ])
    monkeypatch.setitem(sys.modules, "deepseek_harness", runtime.module)
    deps, recorded = _deps(engine)
    frames = _turn(engine, deps, "问题")
    assert runtime.prompts == ["问题", engine.LOST_CALL_NUDGE]
    assert [f["event"] for f in frames] == ["delta", "tool", "tool_input", "tool_result", "delta"]
    assert recorded[0][2:] == ("问题", "答案是 42。")


def test_a_failed_turn_raises_closes_the_runtime_and_records_nothing(engine, monkeypatch):
    runtime = FakeRuntime([[{"type": "turn/end", "data": {"reason": {
        "kind": "error", "error": {"message": "401 invalid api key"}}}}]])
    monkeypatch.setitem(sys.modules, "deepseek_harness", runtime.module)
    deps, recorded = _deps(engine)
    with pytest.raises(RuntimeError, match="401 invalid api key"):
        _turn(engine, deps, "问题")
    assert runtime.harnesses[0].closed and recorded == []


def test_a_token_limit_stop_ends_with_a_notice_and_the_truncated_marker(engine, monkeypatch):
    runtime = FakeRuntime([[_assistant("很长的回答", stop="length"),
                            {"type": "turn/end", "data": {"reason": {"kind": "max-tokens"}}}]])
    monkeypatch.setitem(sys.modules, "deepseek_harness", runtime.module)
    deps, _ = _deps(engine)
    frames = _turn(engine, deps, "问题")
    assert frames[-2] == {"event": "delta", "text": "\n\n" + engine.MAX_TOKENS_NOTICE}
    assert frames[-1] == {"event": "truncated", "truncated": True,
                          "stop_reason": "max_tokens", "continuations": 0}


def test_an_empty_prompt_is_refused_before_any_runtime_starts(engine, monkeypatch):
    runtime = FakeRuntime([])
    monkeypatch.setitem(sys.modules, "deepseek_harness", runtime.module)
    deps, _ = _deps(engine)
    with pytest.raises(ValueError, match="text prompt"):
        _turn(engine, deps, "   ")
    assert runtime.harnesses == []


# ── the session-log mirror ────────────────────────────────────────────────────────────────


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def upload_file(self, path, bucket, key):
        self.objects[key] = Path(path).read_bytes()

    def download_file(self, bucket, key, dest):
        Path(dest).write_bytes(self.objects[key])

    def delete_objects(self, Bucket, Delete):  # noqa: N803 - boto3's parameter names
        for item in Delete["Objects"]:
            self.objects.pop(item["Key"], None)

    def get_paginator(self, _name):
        objects = self.objects

        class Paginator:
            def paginate(self, Bucket, Prefix):  # noqa: N803
                return [{"Contents": [{"Key": k} for k in sorted(objects) if k.startswith(Prefix)]}]

        return Paginator()


def test_the_session_log_is_mirrored_and_restored_into_an_empty_live_root(engine, tmp_path):
    s3 = FakeS3()
    prefix = "memory/store-1/agent1__alice/session_s1/dsh/"
    target = (s3, "bucket", prefix)
    live = tmp_path / "live"
    (live / "ws" / "s1").mkdir(parents=True)
    (live / "ws" / "s1" / "session.v4.jsonl.zstd").write_bytes(b"turn-1")
    (live / "ws" / "s1" / "session.lock").write_bytes(b"")
    s3.objects[prefix + "stale/old.jsonl"] = b"gone"
    assert engine.upload_mirror(target, live) == 1
    # the lock is never mirrored; a mirrored key that is gone locally is removed
    assert s3.objects == {prefix + "ws/s1/session.v4.jsonl.zstd": b"turn-1"}
    # a recycled microVM: an empty live root is restored; a live one is left alone
    fresh = tmp_path / "fresh"
    assert engine.restore_mirror(target, fresh) == 1
    assert (fresh / "ws" / "s1" / "session.v4.jsonl.zstd").read_bytes() == b"turn-1"
    assert engine.restore_mirror(target, fresh) == 0
    # no memory substrate → no mirror, no calls
    assert engine.upload_mirror(None, live) == 0
    assert engine.restore_mirror(None, tmp_path / "x") == 0


def test_the_mirror_lives_beside_the_sessions_snapshots_only_with_a_memory_store(
        engine, monkeypatch):
    s3 = object()
    env = {"store": "store-1", "bucket": "mem", "prefix": "memory"}
    library = types.SimpleNamespace(
        _memory_env=lambda: env, _memory_s3=lambda: s3,
        _memory_ids_ok=lambda actor, session: "/" not in actor)
    monkeypatch.setitem(sys.modules, "launchpad_memory", library)
    assert engine.mirror_target("agent1__alice", "s1") == (
        s3, "mem", "memory/store-1/agent1__alice/session_s1/dsh/")
    assert engine.mirror_target("bad/actor", "s1") is None
    env["store"] = ""
    assert engine.mirror_target("agent1__alice", "s1") is None
