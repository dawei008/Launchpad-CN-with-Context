"""AgentCore 控制面上的操作：按名字找网关、读 runtime、建目标、等就绪、重新同步、删目标。

``control`` 是 ``bedrock-agentcore-control`` 的客户端（或单元测试里的桩）。
"""

from __future__ import annotations

from typing import Any, Callable

from .guard import Identifiers, Refused

#: 目标还在变化中的状态；其余状态都是终态（READY 或各种失败）。
TRANSITIONAL = frozenset({"CREATING", "UPDATING", "SYNCHRONIZING", "DELETING"})
READY = "READY"
TARGET_DESCRIPTION = "COA MCP service for Launchpad agents; outbound auth: gateway IAM role (SigV4)"


def _pages(call: Callable[..., dict[str, Any]], **arguments: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        response = call(**arguments, **({"nextToken": token} if token else {}))
        items += response.get("items", [])
        token = response.get("nextToken")
        if not token:
            return items


def find_gateway(control: Any, name: str) -> dict[str, Any]:
    """名字恰好是 ``name`` 的那一个网关的详情。零个或多个都拒绝：不猜。"""
    matches = [item for item in _pages(control.list_gateways) if item.get("name") == name]
    if len(matches) != 1:
        raise Refused(f"名为 {name!r} 的网关有 {len(matches)} 个，应当恰好 1 个")
    return control.get_gateway(gatewayIdentifier=matches[0]["gatewayId"])


def list_targets(control: Any, gateway_id: str) -> list[dict[str, Any]]:
    return _pages(control.list_gateway_targets, gatewayIdentifier=gateway_id)


def target_endpoint(target: dict[str, Any]) -> str | None:
    """MCP 服务器类型的目标指向的地址；别的类型是 ``None``。"""
    server = ((target.get("targetConfiguration") or {}).get("mcp") or {}).get("mcpServer") or {}
    return server.get("endpoint")


def target_request(ids: Identifiers, gateway_id: str) -> dict[str, Any]:
    """``create_gateway_target`` 的参数：MCP 服务器目标，出站用网关自己的 IAM 角色签名。"""
    return {
        "gatewayIdentifier": gateway_id,
        "name": ids.target_name,
        "description": TARGET_DESCRIPTION,
        "targetConfiguration": {"mcp": {"mcpServer": {"endpoint": ids.runtime_endpoint}}},
        "credentialProviderConfigurations": [
            {
                "credentialProviderType": "GATEWAY_IAM_ROLE",
                "credentialProvider": {"iamCredentialProvider": {"service": "bedrock-agentcore"}},
            }
        ],
    }


def target_summary(target: dict[str, Any]) -> dict[str, Any]:
    synchronized = target.get("lastSynchronizedAt")
    return {
        "targetId": target.get("targetId"),
        "name": target.get("name"),
        "status": target.get("status"),
        "statusReasons": target.get("statusReasons"),
        "endpoint": target_endpoint(target),
        "lastSynchronizedAt": str(synchronized) if synchronized is not None else None,
    }


def wait_target(
    control: Any,
    gateway_id: str,
    target_id: str,
    *,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    timeout: float,
    interval: float,
) -> tuple[dict[str, Any], float]:
    """轮询到目标离开过渡状态或超时。返回（最后读到的详情，等了多少秒）。"""
    started = monotonic()
    while True:
        target = control.get_gateway_target(gatewayIdentifier=gateway_id, targetId=target_id)
        waited = monotonic() - started
        if target.get("status") not in TRANSITIONAL or waited >= timeout:
            return target, round(waited, 1)
        sleep(interval)


def wait_target_gone(
    control: Any,
    gateway_id: str,
    target_id: str,
    *,
    monotonic: Callable[[], float],
    sleep: Callable[[float], None],
    timeout: float,
    interval: float,
) -> tuple[bool, float]:
    """轮询到目标不在网关的目标清单里或超时。"""
    started = monotonic()
    while True:
        gone = all(item.get("targetId") != target_id for item in list_targets(control, gateway_id))
        waited = monotonic() - started
        if gone or waited >= timeout:
            return gone, round(waited, 1)
        sleep(interval)
