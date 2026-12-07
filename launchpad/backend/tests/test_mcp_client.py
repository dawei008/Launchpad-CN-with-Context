"""The console-side MCP client SigV4-signs every call to the shared gateway."""

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from app.core.errors import AppError
from app.services import mcp_client
from app.services.workspace import WorkspaceContext


def _workspace() -> WorkspaceContext:
    ws = WorkspaceContext(account_id="100000000001", region="cn-northwest-1")
    ws.resources["gateway_url"] = "https://gw-1.gateway.bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/mcp"
    return ws


def _stub_credentials(monkeypatch) -> None:
    # WorkspaceContext is a frozen dataclass, so an instance-level
    # `monkeypatch.setattr(ws, "credentials", ...)` raises FrozenInstanceError;
    # patch the class method instead.
    monkeypatch.setattr(
        WorkspaceContext,
        "credentials",
        lambda self: SimpleNamespace(access_key="AK", secret_key="SK", token=None),
    )


def test_tools_list_signs_the_request_with_sigv4(monkeypatch):
    ws = _workspace()
    _stub_credentials(monkeypatch)
    captured = {}

    def fake_post(url, *, headers, content, timeout):
        captured["headers"] = headers
        response = httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "result": {"tools": []}},
            request=httpx.Request("POST", url),
        )
        return response

    with patch("httpx.post", side_effect=fake_post):
        result = mcp_client.tools_list(ws)

    assert result == []
    assert "Authorization" in captured["headers"]
    assert captured["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256")


def test_tools_call_signs_and_posts_the_rpc_body(monkeypatch):
    ws = _workspace()
    _stub_credentials(monkeypatch)
    with patch("httpx.post") as post:
        post.return_value = httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "result": {"ok": True}},
            request=httpx.Request("POST", mcp_client._gateway_url(ws)),
        )
        result = mcp_client.tools_call(ws, "hr-database___list_employees", {"dept": "eng"})
    assert result == {"ok": True}
    sent = post.call_args
    assert sent.kwargs["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256")


def test_unsigned_401_still_raises_the_named_error(monkeypatch):
    ws = _workspace()
    _stub_credentials(monkeypatch)
    with patch("httpx.post") as post:
        post.return_value = httpx.Response(403, text="Forbidden")
        with pytest.raises(AppError) as exc:
            mcp_client.tools_list(ws)
    assert exc.value.code == "gateway.unauthorized"


# ── a data tool the gateway refused for want of a person's identity ──────────────────────


def _answer(error: dict) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": error},
                          request=httpx.Request("POST", "https://gw/mcp"))


def _interceptors_refusal(why: str, stated=None) -> dict:
    """The JSON-RPC error the interceptor's own code answers a data call with."""
    from app.policy.interceptor import core

    answered = core.deny(1, core.coa_refusal_text(why, stated), decision_id="ab" * 16,
                         stage="bt", reason_code=core.COA_IDENTITY_REQUIRED)
    return answered["mcp"]["transformedGatewayResponse"]["body"]["error"]


def _tried(monkeypatch, error: dict) -> AppError:
    ws = _workspace()
    _stub_credentials(monkeypatch)
    with patch("httpx.post", return_value=_answer(error)), pytest.raises(AppError) as exc:
        mcp_client.tools_call(ws, "coa___list_metrics", {})
    return exc.value


def test_every_reason_the_interceptor_names_is_answered_with_its_own_sentence(monkeypatch):
    """Not `gateway.rpc_error`: the code says what happened, `detail.reason` is the word the
    console has a sentence for, the message is the text a conversation shows for it."""
    from app.policy.interceptor import core

    stated = {word: (core.COA_NO_USER_TOKEN, word) for word in core._COA_STATED}
    found = {"no_principal": (core.COA_NO_PRINCIPAL, None), "system_task": (core.COA_NOBODY, None),
             "sealed_token_unreadable": (core.COA_UNREADABLE, None),
             "agent_to_agent": (core.COA_NO_USER_TOKEN, core.COA_PEER),
             "not_stated": (core.COA_NO_USER_TOKEN, None)}
    cases = stated | found
    assert set(cases) == set(core.COA_REASON_SENTENCES)  # a new reason gets a row here
    for word, (why, said) in cases.items():
        error = _tried(monkeypatch, _interceptors_refusal(why, said))
        assert error.code == "gateway.data_identity_required", word
        assert error.detail == {"reason": word, "tool": "coa___list_metrics",
                                "decision_id": "ab" * 16}
        assert error.message == core.coa_refusal_text(why, said)
        assert core.COA_REASON_SENTENCES[word] in error.message
        passing = word in {"token_unavailable", "seal_unavailable", "sealed_token_unreadable"}
        assert error.status_code == (503 if passing else 403), word


def test_the_answer_repeats_nothing_the_gateway_sent(monkeypatch):
    """The message is rebuilt from the reason word: text after it, a word this build has no
    sentence for and a decision id of another shape do not reach the caller."""
    prefix = "Tool Execution Denied: Tool call not allowed due to policy enforcement "
    error = _tried(monkeypatch, {
        "code": -32002, "data": {"decision_id": "<script>"},
        "message": prefix + "[coa_identity_required: no data was read (reason: made_up). "
                            "whatever else the gateway wrote here]"})
    assert error.code == "gateway.data_identity_required"
    assert error.detail == {"reason": "not_stated", "tool": "coa___list_metrics"}
    assert "whatever" not in error.message and "made_up" not in error.message
    # a refusal that names no word
    error = _tried(monkeypatch, {"code": -32002, "message": prefix + "[coa_identity_required]"})
    assert error.detail["reason"] == "not_stated" and error.status_code == 403


@pytest.mark.parametrize("message", [
    "Tool Execution Denied: Tool call not allowed due to policy enforcement "
    "[Policy evaluation denied due to pol_a]",
    "Tool Execution Denied: Tool call not allowed due to policy enforcement "
    "[principal_invalid:bad_signature]",
    # the code somewhere else than at the start of a recognised denial's reason
    "Tool Execution Denied: Tool call not allowed due to policy enforcement "
    "[unknown_caller coa_identity_required: no data was read (reason: builtin_admin).]",
    "coa_identity_required: no data was read (reason: builtin_admin).",
    "Tool Execution Denied: Tool call not allowed due to policy enforcement "
    "[coa_identity_required_x: no data was read (reason: builtin_admin).]",
])
def test_any_other_gateway_error_stays_a_gateway_error(monkeypatch, message):
    error = _tried(monkeypatch, {"code": -32002, "message": message})
    assert error.code == "gateway.rpc_error" and error.status_code == 400


def test_a_refused_listing_is_not_a_data_identity_refusal(monkeypatch):
    """Only a tool CALL is somebody's data call."""
    ws = _workspace()
    _stub_credentials(monkeypatch)
    from app.policy.interceptor import core

    with patch("httpx.post", return_value=_answer(_interceptors_refusal(core.COA_NO_PRINCIPAL))):
        with pytest.raises(AppError) as exc:
            mcp_client.tools_list(ws)
    assert exc.value.code == "gateway.rpc_error"
