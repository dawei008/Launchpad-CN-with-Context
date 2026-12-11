"""按源码取产品里的字面量和小函数，不导入产品的包。

两个产品各有各的依赖，跑这些测试的解释器都没有；这里只执行源码里点名的顶层赋值和函数定义。
用到的三处：两个产品的拒绝文字是不是同一句（``test_data_identity_refusal_words.py``），假网关在“挂着拦截器”
时答的那个拒绝（``wiring_fakes.py``）——它就是拦截器自己的函数拼出来的，不是照着抄的一份——以及假控制台发的
会话 Cookie 的名字和路径（同一个文件）。
"""

from __future__ import annotations

import ast
import functools
import pathlib
from typing import Any

REPO = pathlib.Path(__file__).resolve().parents[2]
INTERCEPTOR = REPO / "launchpad" / "backend" / "app" / "policy" / "interceptor" / "core.py"
AUTH = REPO / "launchpad" / "backend" / "app" / "routers" / "auth.py"


def run(path: pathlib.Path, names: set[str], prefixes: tuple[str, ...] = (), functions: frozenset[str] = frozenset(),
        given: dict[str, Any] | None = None) -> dict[str, Any]:
    """按出现的先后执行源码里对 ``names``（和以 ``prefixes`` 开头的名字）的顶层赋值、``functions`` 里的函数定义。

    只取字面量的赋值和点名的函数，不导入整个模块。
    """
    wanted: list[ast.stmt] = []
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.FunctionDef) and node.name in functions:
            wanted.append(node)
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in names or name.startswith(prefixes):
                wanted.append(node)
    space: dict[str, Any] = {"Any": Any, **(given or {})}
    exec(compile(ast.Module(body=wanted, type_ignores=[]), str(path), "exec"), space)  # noqa: S102 - 本仓库自己的源码
    return space


@functools.cache
def interceptor() -> dict[str, Any]:
    """拦截器拼拒绝文字和 JSON-RPC 错误的那几样（``COA_PEER = object()`` 也是 COA_ 开头的顶层赋值，照样执行）。"""
    return run(INTERCEPTOR, {"_NOT_AGAIN", "_COA_STATED", "_COA_REASON_OF", "JSONRPC_DENY_CODE", "DENY_PREFIX"}, prefixes=("COA_",),
               functions=frozenset({"coa_refusal_reason", "coa_refusal_text", "deny_error"}))


@functools.cache
def session_cookie() -> tuple[str, str]:
    """控制台的会话 Cookie 的名字和路径（后端 ``auth.py`` 的 ``COOKIE_NAME``、``SESSION_COOKIE_PATH``）：替身照它发。"""
    source = run(AUTH, {"COOKIE_NAME", "SESSION_COOKIE_PATH"})
    return source["COOKIE_NAME"], source["SESSION_COOKIE_PATH"]


def interceptor_denial(why: str, stated: Any = None, *, decision_id: str = "0123456789abcdef0123456789abcdef") -> dict[str, Any]:
    """拦截器对一次“没有本人身份”的数据调用答的 JSON-RPC 错误对象。``why`` 是它的判定（``no_principal``、
    ``no_user_token``……），``stated`` 是后端在主体令牌里说的原因。"""
    source = interceptor()
    return source["deny_error"](source["coa_refusal_text"](why, stated), decision_id=decision_id, stage="bt",
                                reason_code=source["COA_IDENTITY_REQUIRED"])
