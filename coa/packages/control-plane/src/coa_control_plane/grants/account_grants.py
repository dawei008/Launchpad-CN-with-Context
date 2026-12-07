# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What becomes of a person's grants when their account ends, or before an address gets a new account.

A grant names a person by the address their token carries (``User::<address>``), and
the identity provider lets a login name, and with it the address, be used again once
its account is deleted. Unless the grants are taken back, whoever is approved under the
name next holds everything the former holder had been granted.

The identity stack's functions end and open accounts, so they ask here, in the same
step (``coa/idp/init/grants.py``): before an account is deleted, and before an address
is given to an account that did not hold it. This module is the handler of a function of
its own (``<prefix>-<env>-account-grants``), which they invoke directly with one of three
actions. It is not an integration of the API: no route leads to it, it does not run
behind the entry's authentication wrapper (the grants API's function refuses a direct
invocation, and stays that way), and whoever may invoke it can read the grants and take
a person's grants back, and nothing else: it cannot make a grant or touch a group's.
Nobody's token is involved: who may end an account is decided where the account is ended.

``revoke-principal-grants``
    ``{"principals": [<address or provider id>, …], "soleOwner": "refuse" | "allow", "by"}``.
    Every grant of those ``User`` principals, on the platform and on every namespace, is
    removed by the handlers the API's own ``DELETE`` routes run
    (``delete_handler``, ``delete_platform_grant_handler``), so whatever a revocation
    does there — the authorizer's version counter — is done here as well.

    A namespace keeps an owner. With ``soleOwner: "refuse"`` nothing is removed while
    one of the principals is the only holder of ``namespace-owner`` on a namespace: the
    answer names those namespaces, and whoever asked keeps the account until the
    namespace is handed to somebody else or deleted. ``"allow"`` is for an address
    nobody holds any more: there is no account to keep.

``list-other-owners``
    ``{"principals": […]}``: read-only. For each namespace one of the principals owns,
    who else holds ``namespace-owner`` on it — ``{"owned": [{"namespaceId",
    "otherOwners": [{"principalType", "principalId"}]}]}``. Whether a namespace keeps
    an owner cannot be decided here alone: another owner grant counts only if it names
    somebody, and only the identity provider knows whether an address still has an
    account or a group a member. The identity stack's function asks this first and
    refuses on its own when no other owner is anybody (``idp/init/grants.py``); the
    refusal of ``revoke-principal-grants`` above is the floor under it — no other owner
    grant at all.

``list-user-grants``
    Every grant made to a person, grouped by principal: read-only, for the inventory
    of grants whose account no longer exists (the identity stack compares it with the
    accounts it holds).

Groups are never touched: a group's grants are the group's.
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from coa_common import sanitize_principal_key
from coa_common.authnz_types import ResourceType
from coa_common.dao import DynamoDBDAO, QueryParams

from .delete_handler import handler as delete_handler
from .delete_platform_grant_handler import handler as delete_platform_handler
from .grant_id import encode_grant_id

logger = structlog.get_logger(__name__)

REVOKE_ACTION = "revoke-principal-grants"
LIST_ACTION = "list-user-grants"
OWNERS_ACTION = "list-other-owners"
ACTIONS = frozenset({REVOKE_ACTION, LIST_ACTION, OWNERS_ACTION})

OWNER_ROLE = "namespace-owner"
_SOLE_OWNER_CHOICES = ("refuse", "allow")
_MAX_PRINCIPALS = 4
_MAX_PRINCIPAL_LENGTH = 320
_SCAN_PAGES = 200
_RESTRICTIONS = ("tableAllowlist", "columnDenylist", "allowedMetrics")


def is_direct_request(event: Any) -> bool:
    """Whether ``event`` is one of this module's actions, sent by invoking the function itself.

    Nothing that came through the API is: a proxy event names ``httpMethod``, ``resource``
    and ``requestContext``, and what a caller of the API writes is inside its ``body``. The
    function is on no route; should somebody ever put it on one, it answers nothing there.
    """
    return (
        isinstance(event, dict)
        and "httpMethod" not in event
        and "resource" not in event
        and "requestContext" not in event
        and event.get("action") in ACTIONS
    )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:  # noqa: ARG001
    """Run one action. Raises on a malformed request and when a revocation is incomplete."""
    if not is_direct_request(event):
        raise ValueError("not an account-grants request")
    region = os.environ.get("AWS_REGION")
    table = os.environ.get("RESOURCE_ROLE_MAPPINGS_TABLE")
    if not region or not table:
        raise RuntimeError("the grants table is not configured for this function")
    dao = DynamoDBDAO(table, region=region)
    if event["action"] == LIST_ACTION:
        unknown = sorted(set(event) - {"action"})
        if unknown:
            raise ValueError(f"{LIST_ACTION} does not take {', '.join(unknown)}")
        return _list_user_grants(dao)
    if event["action"] == OWNERS_ACTION:
        unknown = sorted(set(event) - {"action", "principals"})
        if unknown:
            raise ValueError(f"{OWNERS_ACTION} does not take {', '.join(unknown)}")
        return _list_other_owners(dao, _principal_keys(event.get("principals")))
    unknown = sorted(set(event) - {"action", "principals", "soleOwner", "by"})
    if unknown:
        raise ValueError(f"{REVOKE_ACTION} does not take {', '.join(unknown)}")
    return _revoke(dao, _principal_keys(event.get("principals")), event.get("soleOwner"), event.get("by"))


def _principal_keys(principals: Any) -> list[str]:
    if (
        not isinstance(principals, list)
        or not 1 <= len(principals) <= _MAX_PRINCIPALS
        or not all(isinstance(p, str) and p.strip() and len(p) <= _MAX_PRINCIPAL_LENGTH for p in principals)
    ):
        raise ValueError(f'"principals" is a list of 1 to {_MAX_PRINCIPALS} addresses or provider ids')
    # The same key the grant handlers write and the authorizer reads.
    return list(dict.fromkeys(f"User::{sanitize_principal_key(p.strip())}" for p in principals))


def _grants_of(dao: DynamoDBDAO, principal_key: str) -> list[dict[str, Any]]:
    return dao.query_all(
        QueryParams(
            key_condition="#pk = :pk",
            expression_values={":pk": principal_key},
            expression_names={"#pk": "principalKey"},
            index_name="PrincipalIndex",
        )
    )


def _other_owners(dao: DynamoDBDAO, namespace_id: str, leaving: set[str]) -> list[dict[str, Any]]:
    """The ``namespace-owner`` grants of ``namespace_id`` that are not one of ``leaving``'s."""
    grants = dao.query_all(
        QueryParams(
            key_condition="namespaceKey = :nk",
            expression_values={":nk": f"NS#{namespace_id}"},
            index_name="NamespaceGrantsIndex",
        )
    )
    return [g for g in grants if g.get("role") == OWNER_ROLE and g.get("principalKey") not in leaving]


def _has_another_owner(dao: DynamoDBDAO, namespace_id: str, leaving: set[str]) -> bool:
    return bool(_other_owners(dao, namespace_id, leaving))


def _owned_namespaces(dao: DynamoDBDAO, keys: list[str]) -> tuple[dict[tuple[str, str], dict[str, Any]], list[str]]:
    """Every grant of ``keys`` (by table key), and the namespaces one of them owns."""
    grants: dict[tuple[str, str], dict[str, Any]] = {}
    for key in keys:
        for item in _grants_of(dao, key):
            grants[(item["PK"], item["SK"])] = item
    owned = sorted(
        {
            str(item.get("resourceId"))
            for item in grants.values()
            if item.get("resourceType") == ResourceType.NAMESPACE and item.get("role") == OWNER_ROLE
        }
    )
    return grants, owned


def _list_other_owners(dao: DynamoDBDAO, keys: list[str]) -> dict[str, Any]:
    _grants, owned = _owned_namespaces(dao, keys)
    return {
        "owned": [
            {
                "namespaceId": namespace,
                "otherOwners": [
                    {"principalType": str(g.get("principalType") or ""), "principalId": str(g.get("principalId") or "")}
                    for g in _other_owners(dao, namespace, set(keys))
                ],
            }
            for namespace in owned
        ]
    }


def _summary(item: dict[str, Any]) -> dict[str, Any]:
    platform = item.get("resourceType") == ResourceType.PLATFORM
    summary: dict[str, Any] = {
        "role": item.get("role", ""),
        "grantedBy": item.get("grantedBy", ""),
        "grantedAt": item.get("grantedAt", ""),
        # narrowed to tables, columns or metrics: said, never listed
        "restricted": any(item.get(key) is not None for key in _RESTRICTIONS),
    }
    if not platform:
        summary["namespaceId"] = item.get("resourceId", "")
    return summary


def _revoke(dao: DynamoDBDAO, keys: list[str], sole_owner: Any, by: Any) -> dict[str, Any]:
    if sole_owner not in _SOLE_OWNER_CHOICES:
        raise ValueError('"soleOwner" is "refuse" or "allow"')
    grants, owned = _owned_namespaces(dao, keys)
    if sole_owner == "refuse":
        sole = [namespace for namespace in owned if not _has_another_owner(dao, namespace, set(keys))]
        if sole:
            logger.info("account_grants_kept", reason="sole owner", namespaces=sole, found=len(grants), by=by)
            return {"revoked": 0, "found": len(grants), "soleOwnerOf": sole, "grants": []}

    revoked: list[dict[str, Any]] = []
    failed = 0
    for (pk, sk), item in grants.items():
        grant_id = encode_grant_id(pk, sk)
        kind = item.get("resourceType")
        if kind == ResourceType.PLATFORM:
            answer = delete_platform_handler({"pathParameters": {"grantId": grant_id}}, None)
        elif kind == ResourceType.NAMESPACE:
            answer = delete_handler(
                {"pathParameters": {"namespaceId": str(item.get("resourceId")), "grantId": grant_id}}, None
            )
        else:
            # No handler writes another kind; one that appears is not guessed at.
            answer = {"statusCode": 500}
        status = answer.get("statusCode")
        if status == 200:
            revoked.append(_summary(item))
        elif status != 404:  # 404: gone since it was read
            failed += 1
            logger.error("account_grant_not_revoked", status=status, resource_type=kind)
    logger.info("account_grants_revoked", revoked=len(revoked), found=len(grants), failed=failed, by=by)
    if failed:
        raise RuntimeError(
            f"{failed} of {len(grants)} grants could not be revoked ({len(revoked)} were); ask again to finish"
        )
    return {"revoked": len(revoked), "found": len(grants), "soleOwnerOf": [], "grants": revoked}


def _list_user_grants(dao: DynamoDBDAO) -> dict[str, Any]:
    by_principal: dict[str, list[dict[str, Any]]] = {}
    start_key: dict[str, Any] | None = None
    truncated = True
    for _ in range(_SCAN_PAGES):
        page = dao.scan(
            filter_expression="principalType = :user",
            expression_values={":user": "User"},
            exclusive_start_key=start_key,
        )
        for item in page.items:
            by_principal.setdefault(str(item.get("principalId") or ""), []).append(_summary(item))
        start_key = page.last_evaluated_key
        if not start_key:
            truncated = False
            break
    return {
        "principals": [
            {"principalId": principal, "grants": grants} for principal, grants in sorted(by_principal.items())
        ],
        # True: the table is larger than one request reads; what is listed is not all of it
        "truncated": truncated,
    }
