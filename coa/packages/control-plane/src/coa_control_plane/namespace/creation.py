# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Who is creating a namespace, and how many one person may have created at a time.

The authorizer permits ``createNamespace`` to two kinds of caller: a platform
administrator (any action) and a holder of the ``namespace-creator`` role, which
permits that action and nothing else. This module is the other half of the role,
the part a Cedar policy cannot say:

* **The creator is the owner.** A caller who is not a platform administrator
  creates a namespace for themselves only: the owner the request names must be
  the caller. Without this the role could plant a namespace on somebody else, or
  hand out ownership it never held.
* **A limit on how many.** Every namespace costs a catalog project and a query
  workgroup. The creator's grant carries ``maxNamespaces`` (the largest one among
  the caller's own grant and their groups'; :data:`DEFAULT_MAX_CREATED_NAMESPACES`
  where a grant states none), and a creation takes one of that many *slots*.

A slot is an item of the Namespaces table, ``NS_CREATOR#<principal> / SLOT#<n>``,
naming the namespace it was taken for. It is taken with a conditional write, so
two requests at the same instant cannot both take the last one, and it is free
again when its namespace is gone (the deletion pipeline removed the record) —
nothing has to release it, so nothing can forget to. A slot whose namespace was
never written (the creation failed after taking it and could not give it back)
is free once the creation can no longer be running.

A platform administrator's creations take no slot, whoever the owner is.

Nothing here allows on what it could not find out. A caller who is not a platform
administrator and for whom no creator grant is found is refused, not given a
default (the authorizer may have allowed them on roles it resolved a moment
before the grant was revoked, or through a group whose name this module cannot
read back from the authorizer's comma-joined list). Whether a slot's namespace
still exists is read from the table's leader, one item at a time, so a read that
lags or comes back short cannot free the slot of a namespace that is there. A
token that is not a person's creates only as a platform administrator. Every
refusal is a 403 with a ``code`` the console has a sentence for; a lookup that
fails is raised, and the handler answers it by not creating.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import structlog
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError
from coa_common import sanitize_principal_key
from coa_common.authnz_types import (
    DEFAULT_MAX_CREATED_NAMESPACES,
    MAX_CREATED_NAMESPACES_BOUND,
    NAMESPACE_CREATOR_ROLE,
    PLATFORM_ADMIN_ROLE,
    PrincipalType,
    ResourceType,
)
from coa_common.dao import DynamoDBDAO, QueryParams

logger = structlog.get_logger(__name__)

CODE_NO_CALLER = "namespace.creator_unknown"
CODE_OWNER_NOT_CALLER = "namespace.owner_must_be_creator"
CODE_NOT_A_PERSON = "namespace.creator_not_a_person"
CODE_ROLE_MISSING = "namespace.creator_role_missing"
CODE_LIMIT_REACHED = "namespace.creation_limit_reached"
CODE_BUSY = "namespace.creation_in_progress"

_SLOT_PK_PREFIX = "NS_CREATOR#"
_SLOT_SK_PREFIX = "SLOT#"
# How long a slot whose namespace record does not exist still counts as taken: a
# creation writes the record within the function's own time limit (seconds), and
# the name it reserved lapses after the same five minutes (service.py).
PENDING_SECONDS = 300
# ``tokenType`` of the authorizer's context for a person's token (coa_common.auth.TokenType.JWT).
_PERSON_TOKEN = "JWT"
_CREATOR_GRANT_SORT_KEY = f"{ResourceType.PLATFORM}::GLOBAL#ROLE#{NAMESPACE_CREATOR_ROLE}"


class CreationRefused(Exception):
    """The caller may not create this namespace. ``code`` names the reason for the console."""

    def __init__(self, code: str, message: str, **detail: Any) -> None:
        """A refusal with its ``code``, the sentence, and the numbers the sentence names."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    def body(self) -> dict[str, Any]:
        """The 403 answer's body."""
        return {"message": self.message, "code": self.code, **self.detail}


@dataclass(frozen=True)
class Caller:
    """Who the authorizer said is calling.

    Attributes:
        principal: The principal the caller's grants are stored under (the token's e-mail).
        groups: The caller's groups at the identity provider.
        platform_admin: Whether the caller's resolved roles include ``platform-admin``.
        person: Whether the token is a person's. A direct construction (a test, a
            caller inside the service) states it; the default is the refusing one.
    """

    principal: str
    groups: tuple[str, ...]
    platform_admin: bool
    person: bool = False


def _csv(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        return tuple(part for part in value.split(",") if part)
    return ()


def caller_of(event: dict[str, Any]) -> Caller:
    """The caller, from the authorizer's context.

    Raises:
        CreationRefused: The request carries no caller. A namespace is never created for nobody.
    """
    context = (event.get("requestContext") or {}).get("authorizer") or {}
    principal = context.get("userId") if isinstance(context, dict) else None
    if not isinstance(principal, str) or not principal.strip():
        raise CreationRefused(
            CODE_NO_CALLER,
            "The request does not say who is creating the namespace, so nothing was created.",
        )
    return Caller(
        principal=principal.strip(),
        groups=_csv(context.get("groups")),
        platform_admin=PLATFORM_ADMIN_ROLE in _csv(context.get("globalRoles")),
        person=context.get("tokenType") == _PERSON_TOKEN,
    )


def same_principal(left: str, right: str) -> bool:
    """Whether two principal ids name one account (the comparison grants are stored by)."""
    return sanitize_principal_key(left) == sanitize_principal_key(right)


def require_own(caller: Caller, owner: str) -> None:
    """A caller who is not a platform administrator creates a namespace for themselves only, and is a person."""
    if caller.platform_admin:
        return
    if not caller.person:
        # The role is given to people. An agent's token of a holder does not create for them.
        raise CreationRefused(
            CODE_NOT_A_PERSON,
            "Creating a namespace with the Namespace Creator role takes a person's own sign-in.",
        )
    if same_principal(caller.principal, owner):
        return
    raise CreationRefused(
        CODE_OWNER_NOT_CALLER,
        "You can create a namespace only for yourself: the owner must be your own account. "
        "A platform administrator can create one for somebody else.",
    )


def _stated_limit(grant: dict[str, Any]) -> int:
    """What one creator grant allows. A value that cannot be read allows nothing."""
    stated = grant.get("maxNamespaces")
    if stated is None:
        return DEFAULT_MAX_CREATED_NAMESPACES
    try:
        if isinstance(stated, bool) or int(stated) != stated:
            return 0
        limit = int(stated)
    except (TypeError, ValueError):
        return 0
    return min(limit, MAX_CREATED_NAMESPACES_BOUND) if limit >= 1 else 0


def limit_for(caller: Caller, mappings_dao: DynamoDBDAO) -> int:
    """How many namespaces ``caller`` may have created at one time.

    The largest limit among the creator grants of the caller and of their groups.

    Raises:
        CreationRefused: No creator grant is found for the caller. The authorizer let
            them through, so the grant was revoked a moment ago, or it is a group's
            whose name did not survive the authorizer's context: either way there
            is no number to go by, and nothing is created on a default.
    """
    keys = [f"{PrincipalType.USER}::{sanitize_principal_key(caller.principal)}"]
    keys.extend(f"{PrincipalType.GROUP}::{sanitize_principal_key(group)}" for group in caller.groups)
    limits: list[int] = []
    for key in keys:
        grants = mappings_dao.query_all(
            QueryParams(
                key_condition="#pk = :pk AND #sk = :sk",
                expression_values={":pk": key, ":sk": _CREATOR_GRANT_SORT_KEY},
                expression_names={"#pk": "principalKey", "#sk": "resourceRoleKey"},
                index_name="PrincipalIndex",
            )
        )
        limits.extend(_stated_limit(grant) for grant in grants)
    if not limits:
        raise CreationRefused(
            CODE_ROLE_MISSING,
            "No grant of the Namespace Creator role was found for you, so nothing was created. "
            "If it was just granted or changed, try again in a minute; otherwise ask a platform administrator.",
        )
    return max(limits)


@dataclass(frozen=True)
class Slot:
    """One taken slot: the key of its item."""

    pk: str
    sk: str


def _slot_index(sort_key: str) -> int | None:
    raw = sort_key.removeprefix(_SLOT_SK_PREFIX)
    return int(raw) if raw.isdigit() else None


def take_slot(
    caller: Caller,
    namespace_id: str,
    *,
    limit: int,
    namespaces_dao: DynamoDBDAO,
    now: float | None = None,
) -> Slot:
    """Take one of the caller's ``limit`` slots for ``namespace_id``.

    Raises:
        CreationRefused: Every slot is taken (``namespace.creation_limit_reached``), or the
            free ones were taken by other requests while this one looked
            (``namespace.creation_in_progress``).
    """
    moment = time.time() if now is None else now
    pk = f"{_SLOT_PK_PREFIX}{sanitize_principal_key(caller.principal)}"
    items = namespaces_dao.query_all(
        QueryParams(
            key_condition="PK = :pk AND begins_with(SK, :prefix)",
            expression_values={":pk": pk, ":prefix": _SLOT_SK_PREFIX},
            consistent_read=True,
        )
    )
    taken: dict[int, dict[str, Any]] = {}
    for item in items:
        index = _slot_index(str(item.get("SK", "")))
        if index is None:
            # Not a slot this module wrote. Counted as taken: what it is is not known.
            index = -1 - len(taken)
        taken[index] = item
    alive = _namespaces_that_exist(namespaces_dao, [str(item.get("namespaceId", "")) for item in taken.values()])
    live = {
        index
        for index, item in taken.items()
        if item.get("namespaceId") in alive or (not item.get("created") and _still_being_created(item, moment))
    }
    if len(live) >= limit:
        raise CreationRefused(
            CODE_LIMIT_REACHED,
            f"You have created {len(live)} namespaces and your role allows {limit} at a time. "
            "Delete one you no longer need, or ask a platform administrator to raise your limit.",
            limit=limit,
            created=len(live),
        )
    # Only as many candidates as there is room for: slots above a limit that was
    # lowered since still count, and must not leave room for more than the limit.
    candidates = [index for index in range(limit) if index not in live][: limit - len(live)]
    for index in candidates:
        sk = f"{_SLOT_SK_PREFIX}{index:03d}"
        stale = taken.get(index)
        condition = (
            Attr("PK").not_exists()
            if stale is None
            else Attr("namespaceId").eq(stale.get("namespaceId")) & Attr("reservedAt").eq(stale.get("reservedAt"))
        )
        try:
            namespaces_dao.put(
                {"PK": pk, "SK": sk, "namespaceId": namespace_id, "reservedAt": int(moment)},
                condition=condition,
                auto_timestamp=False,
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                continue
            raise
        return Slot(pk=pk, sk=sk)
    raise CreationRefused(
        CODE_BUSY,
        "Another namespace of yours is being created right now and took the last one your role allows. "
        "Try again in a moment.",
        limit=limit,
    )


def confirm_slot(slot: Slot, namespace_id: str, namespaces_dao: DynamoDBDAO) -> None:
    """Record that the slot's namespace was written: from now on the slot is free as soon as it is gone.

    Best effort: an unconfirmed slot counts while its namespace exists, like a confirmed one,
    and for a few minutes after a deletion that came that quickly.
    """
    try:
        namespaces_dao.update(
            {"PK": slot.pk, "SK": slot.sk},
            {"created": True},
            condition="namespaceId = :ns",
            condition_values={":ns": namespace_id},
            auto_timestamp=False,
        )
    except Exception:
        logger.warning("namespace_creation_slot_confirm_failed", namespace_id=namespace_id)


def release_slot(slot: Slot, namespace_id: str, namespaces_dao: DynamoDBDAO) -> None:
    """Give back a slot whose namespace was not created. Best effort: an unreleased slot frees itself."""
    try:
        held = namespaces_dao.get({"PK": slot.pk, "SK": slot.sk}, consistent_read=True)
        if held and held.get("namespaceId") == namespace_id:
            namespaces_dao.delete({"PK": slot.pk, "SK": slot.sk})
    except Exception:
        logger.warning("namespace_creation_slot_release_failed", namespace_id=namespace_id)


def _still_being_created(slot: dict[str, Any], moment: float) -> bool:
    reserved = slot.get("reservedAt")
    if reserved is None:
        # No time: not known to be over, so it counts.
        return True
    try:
        return moment - float(reserved) < PENDING_SECONDS
    except (TypeError, ValueError):
        return True


def _namespaces_that_exist(namespaces_dao: DynamoDBDAO, namespace_ids: list[str]) -> set[str]:
    """Which of ``namespace_ids`` still have a record, in whatever status.

    One consistent read per namespace (a person has a handful of slots): a batch
    read is eventually consistent and may come back short, and a namespace that
    was merely not read would count as gone and give its place away for good.
    """
    return {
        namespace_id
        for namespace_id in sorted({namespace_id for namespace_id in namespace_ids if namespace_id})
        if namespaces_dao.get({"PK": f"NS#{namespace_id}", "SK": "METADATA"}, projection=["PK"], consistent_read=True)
    }
