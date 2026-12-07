"""Gateway control-plane wrappers (CreateGateway's siblings).

No gateway-invoke transport lives here — see
``templates/sigv4_gateway_transport.py.tmpl`` (generated code) and
``services/mcp_client.py`` (console-side).
"""

from typing import Any

from app.core import paging

_CLIENT_TOKEN_MIN_LENGTH = 33


def _client_token(value: str) -> str:
    if len(value) >= _CLIENT_TOKEN_MIN_LENGTH:
        return value
    return f"launchpad-{value}"


def _paginate(
    client: Any,
    operation: str,
    result_key: str,
    *,
    max_results: int = 100,
    **kwargs: Any,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    request = {**kwargs, "maxResults": max_results}
    for response in paging.pages(getattr(client, operation), request):
        items.extend(response.get(result_key) or [])
    return items


def list_gateways(client: Any) -> list[dict[str, Any]]:
    return _paginate(client, "list_gateways", "items")


def get_gateway(client: Any, gateway_id: str) -> dict[str, Any]:
    return client.get_gateway(gatewayIdentifier=gateway_id)


def list_gateway_targets(client: Any, gateway_id: str) -> list[dict[str, Any]]:
    return _paginate(
        client,
        "list_gateway_targets",
        "items",
        gatewayIdentifier=gateway_id,
    )


def get_gateway_target(
    client: Any,
    gateway_id: str,
    target_id: str,
) -> dict[str, Any]:
    return client.get_gateway_target(
        gatewayIdentifier=gateway_id,
        targetId=target_id,
    )


def list_gateway_target_details(client: Any, gateway_id: str) -> list[dict[str, Any]]:
    return [
        get_gateway_target(client, gateway_id, summary["targetId"])
        for summary in list_gateway_targets(client, gateway_id)
    ]


def synchronize_gateway_target(client: Any, gateway_id: str, target_id: str) -> dict[str, Any]:
    """SynchronizeGatewayTargets for exactly one target.

    The API takes ``targetIdList`` (fixed length 1 in the pinned model) and answers
    ``202 {targets: [GatewayTarget]}``; the caller gets that single target back.
    Pending-auth and static-``mcpToolSchema`` targets are refused by the service
    with ``ConflictException`` — the governance layer gates those before calling.
    """
    response = client.synchronize_gateway_targets(
        gatewayIdentifier=gateway_id,
        targetIdList=[target_id],
    )
    targets = response.get("targets") or []
    return targets[0] if targets else {}


def list_gateway_rate_limits(client: Any, gateway_id: str) -> list[dict[str, Any]]:
    """Every rate limit on a Gateway, following ``nextToken`` to the end."""
    return _paginate(
        client,
        "list_gateway_rate_limits",
        "rateLimits",
        gatewayIdentifier=gateway_id,
    )


def get_gateway_rate_limit(client: Any, gateway_id: str, rate_limit_id: str) -> dict[str, Any]:
    return client.get_gateway_rate_limit(
        gatewayIdentifier=gateway_id,
        rateLimitId=rate_limit_id,
    )


def create_gateway_rate_limit(
    client: Any,
    *,
    gateway_id: str,
    dimension_keys: list[str],
    entries: list[dict[str, Any]],
    description: str | None = None,
    client_token: str | None = None,
) -> dict[str, Any]:
    """CreateGatewayRateLimit with exactly the validated payload.

    ``dimensionKeys`` are fixed for the lifetime of the rate limit; only
    ``entries`` and ``description`` can change afterwards. The service raises
    ``ConflictException`` when the Gateway already has a rate limit with the same
    dimension-key set, or while the Gateway is busy.
    """
    params: dict[str, Any] = {
        "gatewayIdentifier": gateway_id,
        "dimensionKeys": list(dimension_keys),
        "entries": entries,
    }
    if description is not None:
        params["description"] = description
    if client_token:
        params["clientToken"] = _client_token(client_token)
    return client.create_gateway_rate_limit(**params)


def update_gateway_rate_limit(
    client: Any,
    *,
    gateway_id: str,
    rate_limit_id: str,
    entries: list[dict[str, Any]],
    description: str | None = None,
) -> dict[str, Any]:
    """UpdateGatewayRateLimit — ``entries`` use replace semantics."""
    params: dict[str, Any] = {
        "gatewayIdentifier": gateway_id,
        "rateLimitId": rate_limit_id,
        "entries": entries,
    }
    if description is not None:
        params["description"] = description
    return client.update_gateway_rate_limit(**params)


def delete_gateway_rate_limit(
    client: Any, *, gateway_id: str, rate_limit_id: str
) -> dict[str, Any]:
    return client.delete_gateway_rate_limit(
        gatewayIdentifier=gateway_id,
        rateLimitId=rate_limit_id,
    )
