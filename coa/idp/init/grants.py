# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The data service's grants of an account, where the account is ended or an address is given out.

The data service grants a person access by the address their token carries
(``User::<address>``). A login name — and with it the made-up address of an account without
a mailbox — can be used again once its account is deleted, and an operator can give an
account another address. A grant that outlives the account it was made for is then held by
whoever gets the address next: a second person approved under a deleted account's login
name would have its data role from the first sign-in.

So the functions that end an account or give out an address ask the data service, in the
same step, to take the grants back:

* before an account is deleted — its address and its id (:func:`take_back`, refusing while
  the person is the only owner of a data domain: the domain is handed over first);
* before an address is given to an account that did not hold it — an approval, a new
  account, an operator's change of address: nobody holds the address at that moment, so
  what is granted to it was left behind (:func:`take_back_ownerless`).

Always in this order: the grants first, the account after. A step that fails leaves an
account without grants, which asking again finishes — never grants without an account.

They ask a function of the data service that does this and nothing else
(``<prefix>-<env>-account-grants``, named in ``IDP_GRANTS_FUNCTION``), invoked directly: it
removes each grant the way the grants API's own ``DELETE`` routes do. This module is given
no table and no key of the data service; the permission to invoke that one function is all
the identity stack's functions hold there.

Not asked, and said so by answering ``None``: a deployment that names no function (nothing
here has a data service to ask; the identity stack always names one). Every failure raises
and the caller then changes nothing (a connection that was closed while it sat idle is not
one yet: the request is sent once more, ``_invoke``) — a function that is named and does not exist included:
the data service's stacks are updated after the identity stack, so for some minutes of an
upgrade the grants exist and the function does not, and deleting or approving just then
would leave them. Until those stacks are updated no account is ended and no address given
out.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any

import boto3
import idp_init
from botocore.config import Config
from botocore.exceptions import ConnectionClosedError
from botocore.exceptions import ConnectionError as CouldNotConnect

FUNCTION_ENV = "IDP_GRANTS_FUNCTION"
_REVOKE = "revoke-principal-grants"
_LIST = "list-user-grants"
_OWNERS = "list-other-owners"
_ACCOUNT_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
_BY_LIMIT = 64

_lambda_client: Any = None


class GrantsUnavailable(RuntimeError):
    """The data service could not be asked, or did not finish: nothing may be assumed about the grants."""


def _lambda() -> Any:
    global _lambda_client  # noqa: PLW0603
    if _lambda_client is None:
        # One request of a function with a 30 s limit; the caller is itself inside a request
        # (the applications function has 60 s). botocore makes one attempt: a revocation
        # that timed out is finished by asking again, which the caller's caller does. The
        # one case that is tried again is tried here (`_invoke`), where it can be bounded.
        _lambda_client = boto3.client(
            "lambda", config=Config(connect_timeout=5, read_timeout=35, retries={"total_max_attempts": 1})
        )
    return _lambda_client


def function_name() -> str:
    """The grants function this deployment names; empty when it names none."""
    return os.environ.get(FUNCTION_ENV, "").strip()


# A connection that could not carry the request: the kept one was closed by the other side
# while it sat idle (botocore finds out when it writes to it), or none could be made. Not a
# read that timed out - the function may still be working on that request.
_NOT_CARRIED = (ConnectionClosedError, CouldNotConnect)
_ATTEMPTS = 2


def _invoke(client: Any, name: str, request: dict[str, Any]) -> Any:
    """Invoke the function, once more when the connection could not carry the request.

    This function's execution environment stays warm for hours (the console lists
    applications through it), while it asks about grants once in a long while: the
    connection it keeps is then one the other side closed long ago, and the first request
    over it fails before it leaves.

    Asking again is safe whether or not the first request arrived, which this error does
    not say (a connection can also close under an answer). Two of the three requests only
    read. The third takes back every grant of the named principals: carried out twice, the
    second time finds what the first left - nothing - and no grant of anybody else is
    touched; the only thing lost is the count, which is then the second request's. A request
    that keeps failing is still a failure: two attempts, then the caller refuses.
    """
    payload = json.dumps(request).encode()
    for attempt in range(1, _ATTEMPTS + 1):
        try:
            return client.invoke(FunctionName=name, InvocationType="RequestResponse", Payload=payload)
        except _NOT_CARRIED:
            if attempt == _ATTEMPTS:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def _ask(request: dict[str, Any]) -> dict[str, Any] | None:
    name = function_name()
    if not name:
        return None
    client = _lambda()
    try:
        response = _invoke(client, name, request)
    except client.exceptions.ResourceNotFoundException:
        # Named and not there: the data service is older than this function (an upgrade
        # between the identity stack's update and the namespace stack's), or its stacks were
        # not deployed. The first has grants that nothing here could take back.
        raise GrantsUnavailable(
            f"the data service has no function {name} yet, so the grants cannot be taken back: update the "
            "data service's stacks (the namespace stack), then ask again"
        ) from None
    except Exception as exc:  # noqa: BLE001 - whatever kept the question from being answered
        raise GrantsUnavailable(f"the data service's grants could not be asked ({type(exc).__name__})") from None
    try:
        answer = json.loads(response["Payload"].read())
    except (ValueError, KeyError, AttributeError):
        raise GrantsUnavailable("the data service's answer about the grants could not be read") from None
    if response.get("FunctionError") or not isinstance(answer, dict):
        raise GrantsUnavailable("the data service did not take the grants back; ask again")
    return answer


@dataclass(frozen=True)
class TakenBack:
    """What became of the grants. ``asked`` False: there is no data service to ask here."""

    asked: bool = False
    revoked: int = 0
    # the data domains the person alone owns: nothing was taken back
    sole_owner_of: tuple[str, ...] = field(default_factory=tuple)

    def answer(self) -> dict[str, Any]:
        """The keys an action's answer carries: none when nothing was asked."""
        return {"grantsRevoked": self.revoked} if self.asked else {}


def _take_back(principals: list[str], sole_owner: str, by: Any) -> TakenBack:
    wanted = list(dict.fromkeys(p for p in principals if p))
    if not wanted:
        return TakenBack()
    request: dict[str, Any] = {"action": _REVOKE, "principals": wanted, "soleOwner": sole_owner}
    if isinstance(by, str) and by:
        request["by"] = by[:_BY_LIMIT]
    answer = _ask(request)
    if answer is None:
        return TakenBack()
    revoked, sole = answer.get("revoked"), answer.get("soleOwnerOf")
    if not isinstance(revoked, int) or isinstance(revoked, bool) or not isinstance(sole, list):
        raise GrantsUnavailable("the data service's answer does not say what became of the grants")
    return TakenBack(asked=True, revoked=revoked, sole_owner_of=tuple(str(namespace) for namespace in sole))


def _somebody(admin: idp_init.KeycloakAdmin, config: idp_init.IdpConfig, owner: Any, leaving: set[str]) -> bool:
    """Whether an owner grant names somebody who stays.

    A person with an account, or a group with a member other than the account that is
    leaving (*leaving*: its address and its id).
    """
    if not isinstance(owner, dict):
        return False
    kind, name = owner.get("principalType"), str(owner.get("principalId") or "").strip()
    if not name:
        return False
    if kind == "User":
        return holds_account(admin, config, name)
    if kind == "Group":
        group_id = idp_init.find_group(admin, name)
        if group_id is None:
            return False
        _s, _h, members = admin.request(
            "GET", f"/{idp_init.REALM}/groups/{group_id}/members", query={"max": str(len(leaving) + 1)}
        )
        return any(
            str(member.get("id")) not in leaving and str(member.get("email") or "").lower() not in leaving
            for member in members or []
        )
    return False  # an agent, a service: not somebody a data domain can be left with


def take_back(
    admin: idp_init.KeycloakAdmin, config: idp_init.IdpConfig, principals: list[str], *, by: Any = None
) -> TakenBack:
    """Take back every grant of an account that is about to end: its address and its id.

    Nothing is taken back while the person is the only owner of a data domain
    (``sole_owner_of``): the caller keeps the account and says which domains. Another
    ``namespace-owner`` grant keeps a domain only when it names somebody — a person who
    has an account in the realm, or a group somebody else is in. One left to an address
    nobody holds (an account deleted in the provider's own console), or to a group that is
    empty once this account is gone, would leave the domain with no owner.

    Raises:
        GrantsUnavailable: The grants were not all taken back. The account stays.
    """
    wanted = list(dict.fromkeys(p for p in principals if p))
    if not wanted:
        return TakenBack()
    answer = _ask({"action": _OWNERS, "principals": wanted})
    if answer is None:
        return TakenBack()
    owned = answer.get("owned")
    if not isinstance(owned, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("otherOwners"), list) for entry in owned
    ):
        raise GrantsUnavailable("the data service's answer does not say who else owns the data domains")
    leaving = {p.strip().lower() for p in wanted}
    sole = sorted(
        str(entry.get("namespaceId"))
        for entry in owned
        if not any(_somebody(admin, config, owner, leaving) for owner in entry["otherOwners"])
    )
    if sole:
        return TakenBack(asked=True, sole_owner_of=tuple(sole))
    return _take_back(wanted, "refuse", by)


def take_back_ownerless(principals: list[str], *, by: Any = None) -> TakenBack:
    """Take back what is granted to names no account holds.

    An address before an account gets it; the names of an account that is gone. The caller
    has established that nobody holds any of *principals* now. There is no account whose
    data domain would lose its owner, so every grant goes.

    Raises:
        GrantsUnavailable: The grants were not all taken back. The address is not given out.
    """
    return _take_back(principals, "allow", by)


def holds_account(admin: idp_init.KeycloakAdmin, config: idp_init.IdpConfig, principal: str) -> bool:
    """Whether an account of the realm is the person a grant names: by its address, its id or its login name."""
    name = principal.strip()
    if "@" in name:
        return idp_init.find_user(admin, config, name.lower()) is not None
    if _ACCOUNT_ID.fullmatch(name):
        status, _h, user = admin.request("GET", f"/{idp_init.REALM}/users/{name}", allow=(404,))
        if status != 404 and user:
            return True
    return bool(name) and idp_init.find_user_by_username(admin, config, name.lower()) is not None


def every_persons_grants() -> dict[str, Any] | None:
    """Every grant made to a person, by principal, as the data service lists it; ``None`` when not asked."""
    answer = _ask({"action": _LIST})
    if answer is not None and not isinstance(answer.get("principals"), list):
        raise GrantsUnavailable("the data service's answer does not list the grants")
    return answer


def sole_owner_refusal(what: str, taken: TakenBack) -> str:
    """The sentence an operator or administrator reads when a data domain would lose its only owner."""
    return (
        f"{what}: this person is the only owner of {len(taken.sole_owner_of)} data domain(s) "
        f"({', '.join(taken.sole_owner_of)}). Give each another owner, or delete it, in the data "
        "service first; nothing was changed"
    )
