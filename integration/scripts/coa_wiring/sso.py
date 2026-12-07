"""以身份源里的一个账号登录 Launchpad 控制台，替它“试调一个工具”。

带着一枚**有效的**用户令牌调 COA，只有控制台做得到：令牌由控制台的后端用它存着的刷新令牌向身份源换，
不出现在任何接口的应答里，登录客户端的密钥也只在控制台主机上。所以这里不去取令牌，而是像一个登录了的用户那样
调 ``POST /api/tools/call``：后端给这次调用带上该用户的令牌和 ``agentId: "hub"``，经网关、拦截器到 COA。
这也正是部署后要验的整条通路。

登录走的是验收驱动（``integration/acceptance/lpcoa_acceptance``）里的同一套代码：从控制台的“统一登录”出发，
在身份源的表单上登录，回到控制台；只信任给定的那一份 CA。密码、会话 Cookie、授权码不进任何输出。
"""

from __future__ import annotations

import pathlib
import re
import sys
from typing import Any

#: <检出>/integration/acceptance：这个文件是 <检出>/integration/scripts/coa_wiring/sso.py。
_ACCEPTANCE_DIR = pathlib.Path(__file__).resolve().parents[2] / "acceptance"
if str(_ACCEPTANCE_DIR) not in sys.path:
    sys.path.insert(0, str(_ACCEPTANCE_DIR))

from lpcoa_acceptance import idp  # noqa: E402
from lpcoa_acceptance.console import Console  # noqa: E402
from lpcoa_acceptance.http import Agent, UrllibTransport  # noqa: E402

TOOLS_CALL_PATH = "/api/tools/call"
STATUS_PATH = "/api/auth/status"
#: 控制台给 ``POST /api/tools/call`` 定的权限（``launchpad/backend/app/core/route_policy.py``：一次工具调用可以经网关的
#: 目标改到外面的系统，所以和建 Agent 是同一项），和它在“用户”页上的名字。
TOOL_CALL_PERMISSION = "agents.deploy"
TOOL_CALL_PERMISSION_LABEL = "部署"
_REASON_WORD = re.compile(r"[a-z][a-z0-9_]{0,31}")
SIGNED_IN = "console"


class SsoError(Exception):
    """没能以这个账号登录控制台，或者控制台没有按预期作答。消息里没有凭证。"""


class SignedInUser:
    """一个经身份源登录了控制台的账号。"""

    def __init__(self, console: Any) -> None:
        self._console = console

    def sign_in(self, login: str, password: str, issuer: str) -> None:
        result = self._console.sso_sign_in(idp.Account(login, password), issuer)
        if result.kind != SIGNED_IN:
            # code：控制台的错误码，或身份源页面上的错误文字；都不含凭证。
            raise SsoError(f"账号 {login} 没有登录进控制台：{result.kind} {result.code}".rstrip())
        self._require_tool_calls(login)

    def _require_tool_calls(self, login: str) -> None:
        """这个账号能经控制台调工具吗。不能的话现在就说缺什么，不等调用被拒（403 ``auth.permission_required``）。

        控制台说得出它有哪些权限（``GET /api/auth/status``，只读）。读不出来不拦：调用自己会说。
        """
        response = self._console.call("GET", STATUS_PATH)
        document = response.json() if response.status == 200 else None
        held = document.get("permissions") if isinstance(document, dict) else None
        if isinstance(held, list) and TOOL_CALL_PERMISSION not in held:
            raise SsoError(
                f"账号 {login} 在控制台里没有“{TOOL_CALL_PERMISSION_LABEL}”这项权限（{TOOL_CALL_PERMISSION}）：经控制台调工具"
                f"（POST {TOOLS_CALL_PATH}）要它，新批准的成员默认没有。请控制台管理员在“配置中心”的“用户”里给这个账号勾上，再跑"
            )

    def call_tool(self, name: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        """``POST /api/tools/call``。返回 ``{"http", "isError", "text"}``；控制台自己报错时 ``isError`` 是 ``None``，
        ``text`` 是它的错误码——拦截器因为没有本人身份拒了这次调用时（``gateway.data_identity_required``）后面跟着
        它说的原因词，如 ``gateway.data_identity_required (reason: seal_unavailable)``。"""
        response = self._console.call("POST", TOOLS_CALL_PATH, {"name": name, "arguments": arguments}, timeout=timeout)
        document = response.json()
        document = document if isinstance(document, dict) else {}
        if response.status != 200:
            detail = document.get("detail")
            reason = detail.get("reason") if isinstance(detail, dict) else None
            said = f" (reason: {reason})" if isinstance(reason, str) and _REASON_WORD.fullmatch(reason) else ""
            return {"http": response.status, "isError": None, "text": str(document.get("code") or "") + said}
        text = " ".join(
            str(block.get("text", "")) for block in document.get("content", []) if isinstance(block, dict)
        ).strip()
        return {"http": 200, "isError": bool(document.get("isError")), "text": text}


def signed_in_user(base_url: str, ca_file: str, workspace: str) -> SignedInUser:
    """真实的那一个：只信任 ``ca_file``，一只自己的 Cookie 罐。"""
    return SignedInUser(Console(Agent(UrllibTransport(ca_file), user_agent="coa-wiring"), base_url, workspace))
