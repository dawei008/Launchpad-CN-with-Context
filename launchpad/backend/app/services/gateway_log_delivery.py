"""Whether AgentCore delivers its own application logs for a resource the asking person's
data token passes through (docs/cn/interfaces/coa-delegation.md §7).

The interceptor writes the person's data token onto the data call it sends on. By default
AgentCore keeps no record of that request. With a log delivery of type ``APPLICATION_LOGS``
on the gateway, the gateway's own log carries each request as it was sent on, body included
(``body.requestBody``): one line per data call, with the token in it, in whatever the
delivery's destination is (CloudWatch Logs, S3, Firehose). AgentCore documents the same of a
runtime's application logs (``request_payload``), and for the data service's runtime that
payload is this request.

Nothing in the product creates such a delivery; somebody with the account's console or
``logs:PutDeliverySource`` / ``logs:CreateDelivery`` can. This module only READS whether one
exists — ``logs:DescribeDeliverySources`` and ``logs:DescribeDeliveries``, which return
configuration and never a log line.

The answer has three states, and a read that failed is never the second one:
``on`` (a delivery exists), ``off`` (none does), ``unknown`` (it could not be read).
"""

from __future__ import annotations

from typing import Any

LOG_TYPE = "APPLICATION_LOGS"
ON, OFF, UNKNOWN = "on", "off", "unknown"
GATEWAY, DATA_RUNTIME = "gateway", "data_runtime"
NAMES = {GATEWAY: "the gateway", DATA_RUNTIME: "the data service's runtime"}
# an account holds a few dozen delivery sources at most; a listing that never ends is a
# client that cannot be trusted, and the answer is then "unknown"
_MAX_PAGES = 50


def _logs_client(ctx: Any) -> Any:
    return ctx.client("logs")


def _rows(client: Any, operation: str, key: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    token: str | None = None
    for _ in range(_MAX_PAGES):
        page = getattr(client, operation)(**({"nextToken": token} if token else {}))
        rows += page.get(key) or []
        token = page.get("nextToken")
        if not token:
            return rows
    raise RuntimeError(f"{operation} did not end after {_MAX_PAGES} pages")


def _kind(arn: str, wanted: dict[str, str]) -> str | None:
    """Which watched resource a delivery source's ARN is — the resource itself or something
    under it (an endpoint of the runtime)."""
    for kind, resource in wanted.items():
        if arn == resource or arn.startswith(resource + "/"):
            return kind
    return None


def _why(exc: Exception) -> str:
    """The error's class and, for an AWS refusal, its code — never its text (it names ARNs)."""
    code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
    return f"{type(exc).__name__}: {code}" if code else type(exc).__name__


def read(ctx: Any, resources: dict[str, str]) -> dict[str, Any]:
    """``resources`` maps a kind (``GATEWAY``, ``DATA_RUNTIME``) to that resource's ARN.

    ``{"state", "reason", "deliveries"}``: each delivery of the resources' application logs
    with its ``resource`` kind, its ``id`` and ``source`` (what removing it needs), the
    ``destination_type`` (``CWL`` | ``S3`` | ``FH``) and the delivery destination's name. A
    delivery source nothing is delivered from records nothing and is not listed."""
    wanted = {kind: arn for kind, arn in resources.items() if arn}
    try:
        client = _logs_client(ctx)
        sources: dict[str, str] = {}
        for source in _rows(client, "describe_delivery_sources", "deliverySources"):
            if source.get("logType") != LOG_TYPE:
                continue
            kinds = [_kind(str(arn), wanted) for arn in source.get("resourceArns") or []]
            if any(kinds):
                sources[str(source.get("name"))] = next(kind for kind in kinds if kind)
        deliveries = _rows(client, "describe_deliveries", "deliveries") if sources else []
    except Exception as exc:  # noqa: BLE001 — unreadable is an answer of its own, not a crash
        return {"state": UNKNOWN, "reason": _why(exc), "deliveries": []}
    found = [{"resource": sources[str(row.get("deliverySourceName"))],
              "id": row.get("id"), "source": row.get("deliverySourceName"),
              "destination_type": row.get("deliveryDestinationType"),
              "destination": str(row.get("deliveryDestinationArn") or "").rsplit(":", 1)[-1]}
             for row in deliveries if str(row.get("deliverySourceName")) in sources]
    return {"state": ON if found else OFF, "reason": None, "deliveries": found}


def summary(answer: dict[str, Any]) -> dict[str, Any]:
    """What a page is given: the state, which resources and which kinds of destination —
    no name, id or ARN."""
    deliveries = answer.get("deliveries") or []
    return {"state": answer.get("state"),
            "resources": sorted({row["resource"] for row in deliveries}),
            "destination_types": sorted({str(row.get("destination_type") or "")
                                         for row in deliveries} - {""})}


def finding(answer: dict[str, Any]) -> str:
    """The sentence for an operator when a delivery is on: what is recorded, where, and the
    two commands that remove each delivery."""
    deliveries = answer.get("deliveries") or []
    where = "; ".join(
        f"{NAMES.get(row['resource'], row['resource'])} → {row.get('destination_type')} "
        f"destination {row.get('destination')!r} (delivery {row.get('id')}, source "
        f"{row.get('source')!r})" for row in deliveries)
    return ("AgentCore delivers application logs for a resource every data call passes "
            f"through: {where}. Each data call's request is recorded there with the asking "
            "person's data token in it (valid for 15 minutes). Remove each delivery — aws "
            "logs delete-delivery --id <delivery>, then aws logs delete-delivery-source "
            "--name <source> — and run this again; what to do about the lines already "
            "recorded is in the deployment guide's FAQ (“网关的应用日志”)")


def unconfirmed(answer: dict[str, Any]) -> str:
    """The sentence when the deliveries could not be read: not confirmed, never "none"."""
    return ("whether AgentCore delivers application logs for the gateway or the data "
            f"service's runtime could NOT be confirmed ({answer.get('reason')}): this is "
            "not “no delivery”. Look yourself — aws logs describe-delivery-sources lists a "
            "source of logType APPLICATION_LOGS for the resource if one exists")
