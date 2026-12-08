# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Deciding applications for an account: list them a page at a time, approve one, reject one or several.

An application is an account somebody registered on the realm's own page, with a login name
and a password of their choice, and that cannot sign in. It is told by what the account
carries (``registration.not_an_application``, ``registration.accounts_apart``): no
``approved`` role, no e-mail address, the contact address the page leaves, no group. It
waits until an administrator decides it: nothing limits how many wait, and nothing deletes
one for its age. So no action reads every application: a listing is one page, which the
realm pages and counts itself, and a decision reads the accounts it names. The actions of
the applications function (``handler.applications_handler``) that list and decide **each
act on such an account only**: none of them can change, disable or delete an account that
may sign in, create an account, set a password, or give a group that is not on the
deployment's list.

One more, :func:`delete_approved_account`, is the reverse of an approval and nothing wider:
it deletes an account that came in through that page **and was approved**, as the approval
left it - the contact address of the page, the made-up address an approval gives, no group
but the ones an approval may give. An account an operator opened, one an operator has since
put into another group or given an address of its own, and the first administrator are not
this function's to delete (:func:`_why_not_an_approval`). What the console let in, the
console may take out; everything else stays the administration function's.

An account without the role that is *not* an application - it has an address, it is in a
group, it lacks the contact address - is an account whose mark went missing, or one made by
hand. It is reported (``unclassified``) and nothing here approves, rejects or deletes it.
A rejection is further held back, each on its own (:func:`_why_kept`): nothing is deleted
while the realm's sign-in flow is not the one that asks for the role, or while nobody holds
the role; never the first administrator, an account in a group, or one that ever finished
signing in. A realm that had the gate and is bound to another sign-in flow now has its
registration page closed, and the scheduled run says so (:func:`_unbound`,
:func:`check_applications`).

The two actions that end an account or give out an address - the approval and the deletion
of an approved account - have the data service take back, first, what it has granted to that
account or address (``grants.py``): a login name can be applied for again, and the grants of
the account that held it before must not wait for the next one. Rejecting needs none of it: an application
has no address yet, and what is granted to the address its login name would get is taken
back when somebody is approved under it.

Approving does not vouch for a mailbox. The address the applicant typed stays what it was, a
contact detail; the account's ``email`` — the principal COA grants access to — becomes the
made-up ``<login name>@<realm>.invalid`` of an account without a mailbox, exactly as for an
account an operator opens without an address. Giving the account a real address remains an
operator's ``add-user``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import grants
import idp_init
import registration

# Groups an approval may put the account into, when the deployment names none: the group of
# the console's users, which a data domain's owner grants a role to once for all of them.
DEFAULT_GROUPS = ("launchpad-users",)
_CONTACT_LIMIT = 254
_BY_LIMIT = 64
# How many applications one listing answers, unless it asks for fewer; the most it may ask for;
# the most one call rejects. An answer and a call stay the same size however many wait.
PAGE = 50
PAGE_MOST = 100
BATCH_MOST = 100
_NOT_INSTALLED = "the realm's sign-in flow does not ask for the approved role yet: run the initializer first"
_ROLE_LOST = "nobody in the realm holds the approved role, which is a role that was lost, not a realm of applications"
_SEARCH = re.compile(rf"[a-z0-9._-]{{1,{registration.LOGIN_NAME_MAX_LENGTH}}}")


@dataclass(frozen=True)
class Settings:
    """What the deployment decides about applications.

    Attributes:
        groups: The groups an approval may add the account to. Never the administrators' group.
        first_admin: The first administrator's login name, when the deployment names one:
            never rejected, whatever the account looks like.
    """

    groups: tuple[str, ...] = DEFAULT_GROUPS
    first_admin: str | None = None


def settings_from_env(env: dict[str, str], *, admin_group: str = idp_init.DEFAULT_ADMIN_GROUP) -> Settings:
    """Read ``IDP_APPLICATION_GROUPS`` (comma separated).

    Also the first administrator's name, from ``IDP_ADMIN_USERNAME`` / ``IDP_ADMIN_EMAIL`` as
    the initializer reads it.

    Raises:
        ValueError: An administrators' group is on the list, or a name is not a group's.
    """
    raw_groups = env.get("IDP_APPLICATION_GROUPS")
    groups = (
        tuple(name.strip() for name in raw_groups.split(",") if name.strip())
        if raw_groups is not None
        else DEFAULT_GROUPS
    )
    for name in groups:
        if any(c in name for c in " ,/") or name in (admin_group, idp_init.CONSOLE_ADMIN_GROUP):
            # An approval decided in the console must never be able to make an administrator, of COA
            # or of the console itself: only an operator puts somebody in one of those groups.
            raise ValueError(f"IDP_APPLICATION_GROUPS may not name {name!r}")
    admin_name, admin_email = (env.get("IDP_ADMIN_USERNAME") or "").strip(), (env.get("IDP_ADMIN_EMAIL") or "").strip()
    first_admin = None
    if admin_name:
        first_admin = idp_init.normalize_username(admin_name)
    elif admin_email:
        first_admin = idp_init.normalize_email(admin_email)
    return Settings(groups=groups, first_admin=first_admin)


def _contact(user: dict[str, Any]) -> str:
    """What the applicant typed as their address: text for a person to read, nothing more."""
    return registration.contact_of(user)[:_CONTACT_LIMIT]


def _applied_at(user: dict[str, Any]) -> str | None:
    created = user.get("createdTimestamp")
    if not isinstance(created, int) or created <= 0:
        return None
    return datetime.fromtimestamp(created / 1000, UTC).isoformat().replace("+00:00", "Z")


def _describe(admin: idp_init.KeycloakAdmin, user: dict[str, Any]) -> dict[str, Any]:
    name = str(user.get("username") or "")
    return {
        "id": str(user["id"]),
        "username": name,
        "contactEmail": _contact(user),
        # The address the account gets if it is approved: the one an application that keeps its own
        # list of accounts (the console) will see in the tokens, and can check for a clash beforehand.
        "email": idp_init.placeholder_email(name) if "@" not in name else None,
        "appliedAt": _applied_at(user),
        # The address the entry saw when the form was submitted; None when the realm no longer knows.
        "source": registration.registration_source(admin, idp_init.REALM, str(user["id"])),
        # Why this one cannot be approved (only rejected), or None.
        "problem": registration.login_name_problem(name),
    }


def _unbound(admin: idp_init.KeycloakAdmin) -> dict[str, Any] | None:
    """The state of the registration page while the realm's sign-in flow is not the gate's; ``None`` when it is.

    While it is not, "without the role" means nothing and no account is listed, decided or
    deleted. Two cases, told apart by whether the realm carries a trace of the gate:

    * none, and the realm takes no registrations: the initializer never ran here
      (``"not installed"``). Nothing is touched and nothing is reported;
    * none, **and the registration page is open**: a realm without the gate must not take
      registrations (the initializer itself creates a realm with the page closed) - whoever
      registers there is signed in at once. It is a realm made by hand, or one from which
      every trace of the gate was removed (the role deleted, both flows bound back to
      Keycloak's own, the gate's flows deleted), which looks the same. The page is
      **closed** and the answer says so (``"gate changed"`` with ``problem``), once: with
      the page closed it is the first case;
    * the role or one of the gate's flows exists: the gate was here and the realm was bound
      to another flow - every application can sign in - or the initializer is in the middle
      of its first run. The registration page is **closed** and the answer says why
      (``"gate changed"`` with ``problem``), which the scheduled run reports.
    """
    if registration.gate_bound(admin, idp_init.REALM):
        return None
    if registration.gate_was_installed(admin, idp_init.REALM):
        return registration.apply_registration_switch(admin, idp_init.REALM)
    _s, _h, representation = admin.request("GET", f"/{idp_init.REALM}")
    if not (representation or {}).get("registrationAllowed"):
        return {"open": False, "reason": "not installed"}
    admin.request("PUT", f"/{idp_init.REALM}", {"registrationAllowed": False})
    return {
        "open": False,
        "reason": "gate changed",
        "problem": "the realm took registrations although nothing in it holds an unapproved account back "
        "(no approved role, none of the gate's flows)",
    }


def _whole_number(value: Any, name: str, *, least: int, most: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not least <= value <= most:
        raise ValueError(f'"{name}" is a whole number from {least} to {most}')
    return value


def _search(value: Any) -> str | None:
    """What a listing's ``search`` asks for: a part of a login name, in the characters one has."""
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _SEARCH.fullmatch(value.strip().lower()):
        raise ValueError(
            f'"search" is a part of a login name: at most {registration.LOGIN_NAME_MAX_LENGTH} '
            "letters, digits, dots, underscores or hyphens"
        )
    return value.strip().lower()


def list_applications(
    admin: idp_init.KeycloakAdmin,
    settings: Settings,
    *,
    first: Any = 0,
    size: Any = PAGE,
    search: Any = None,
) -> dict[str, Any]:
    """One page of the applications that wait, by login name; how many wait; and whether the form is open.

    ``first`` and ``size`` (at most :data:`PAGE_MOST`) say which page, ``search`` keeps the
    login names that contain it, and ``total`` counts every application it keeps. What one
    listing reads does not grow with the number of applications: the realm pages and counts
    them itself (``registration.application_page``), and the accounts apart are read from
    what only an administrator's path makes (``registration.accounts_apart``).

    ``unclassified`` names the accounts that cannot sign in and are not applications, each
    with why, and ``unclassifiedTotal`` counts them, those that cannot be named included:
    nothing here can act on them, an operator has to.

    Raises:
        ValueError: ``first``, ``size`` or ``search`` is not one this listing takes.
    """
    first = _whole_number(first, "first", least=0, most=10_000_000)
    size = _whole_number(size, "max", least=1, most=PAGE_MOST)
    search = _search(search)
    unbound = _unbound(admin)
    if unbound is not None:
        return {
            "applications": [],
            "total": 0,
            "unclassified": [],
            "unclassifiedTotal": 0,
            "groups": list(settings.groups),
            "registration": unbound,
        }
    approved = registration.approved_user_ids(admin, idp_init.REALM)
    apart = registration.accounts_apart(admin, idp_init.REALM, approved)
    kept_apart = {entry["id"] for entry in apart.named}
    page, selected = registration.application_page(admin, idp_init.REALM, first=first, size=size, search=search)
    # The query also selects the accounts apart that look like an application at first sight.
    also_selected = sum(1 for user in apart.shaped if search is None or search in str(user.get("username") or ""))
    switch = registration.apply_registration_switch(admin, idp_init.REALM)
    return {
        "applications": [
            _describe(admin, user)
            for user in page
            if str(user["id"]) not in approved
            and str(user["id"]) not in kept_apart
            and not registration.is_service_account(user)
        ],
        "total": max(selected - also_selected, 0),
        "unclassified": apart.named,
        "unclassifiedTotal": len(apart.named) + apart.unnamed,
        # The groups an approval may add the account to (IDP_APPLICATION_GROUPS).
        "groups": list(settings.groups),
        "registration": switch,
    }


def find_application(admin: idp_init.KeycloakAdmin, settings: Settings, *, user_id: Any) -> dict[str, Any]:
    """The application of that id, described as a listing describes it, or none: ``{"applications": [...]}``.

    What the console reads before it approves one, instead of the whole list.

    Raises:
        ValueError: The id is malformed, or the realm does not hold applications back.
    """
    _check_id(user_id)
    unbound = _unbound(admin)
    if unbound is not None:
        return {"applications": [], "groups": list(settings.groups), "registration": unbound}
    status, _h, user = admin.request("GET", f"/{idp_init.REALM}/users/{user_id}", allow=(404,))
    found = status != 404 and bool(user) and _why_not_application(admin, user) is None
    return {
        "applications": [_describe(admin, user)] if found else [],
        "groups": list(settings.groups),
        "registration": registration.apply_registration_switch(admin, idp_init.REALM),
    }


def _why_not_application(admin: idp_init.KeycloakAdmin, user: dict[str, Any]) -> str | None:
    """Why the account, as it is at the provider right now, is not an application; ``None`` when it is one."""
    user_id = str(user["id"])
    if registration.is_approved(admin, idp_init.REALM, user_id):
        return "it was approved, or an operator opened it"
    why = registration.not_an_application(user)
    if why:
        return why
    groups = registration.group_names_of(admin, idp_init.REALM, user_id)
    if groups:
        return f"it is in a group ({', '.join(groups)})"
    return None


def _why_kept(admin: idp_init.KeycloakAdmin, settings: Settings, user: dict[str, Any]) -> str | None:
    """Why an application must not be deleted all the same; ``None`` when nothing speaks against it.

    Asked right before a delete, after :func:`_why_not_application`: these hold whatever the
    account looks like, so that one wrong reading of what an application is cannot cost a
    real account.
    """
    name = str(user.get("username") or "")
    if settings.first_admin and name == settings.first_admin:
        return "it is the first administrator"
    if registration.has_signed_in(admin, idp_init.REALM, str(user["id"])):
        return "it has signed in before: an application never has"
    return None


def _check_id(user_id: Any) -> None:
    if (
        not isinstance(user_id, str)
        or not user_id
        or len(user_id) > 64
        or not all(c.isalnum() or c == "-" for c in user_id)
    ):
        raise ValueError('name the application by its "id" (as list-applications gave it) and its "username"')


def _named_account_names(user_id: Any, username: Any) -> None:
    """Refuse an action whose id or login name is malformed, before anything is contacted."""
    _check_id(user_id)
    if not isinstance(username, str) or not username:
        raise ValueError('name the application by its "id" (as list-applications gave it) and its "username"')


def _require_bound(admin: idp_init.KeycloakAdmin) -> None:
    """Refuse to decide anything while the realm does not hold applications back (:func:`_unbound`)."""
    unbound = _unbound(admin)
    if unbound is not None:
        if unbound["reason"] == "not installed":
            raise ValueError(_NOT_INSTALLED)
        raise ValueError(
            f"nothing is decided now: {unbound.get('problem')}. The registration page was closed; "
            "run the initializer first"
        )


def _named_account(
    admin: idp_init.KeycloakAdmin, user_id: Any, username: Any, *, gate_checked: bool = False
) -> dict[str, Any] | None:
    """The account an action names, as the realm holds it now; ``None`` when there is no such account.

    Named twice on purpose - by the account's id and by its login name - and both must
    agree: the id is what the list gave, the name is what the administrator read.
    *gate_checked*: the caller asked :func:`_require_bound` already.

    Raises:
        ValueError: The names are malformed or disagree, or the realm does not hold applications back.
    """
    _named_account_names(user_id, username)
    if not gate_checked:
        _require_bound(admin)
    status, _h, user = admin.request("GET", f"/{idp_init.REALM}/users/{user_id}", allow=(404,))
    if status == 404 or not user:
        return None
    if str(user.get("username") or "") != username.strip().lower():
        raise ValueError("the id and the login name do not belong to the same account")
    return dict(user)


def _application(
    admin: idp_init.KeycloakAdmin, user_id: Any, username: Any, *, gate_checked: bool = False
) -> dict[str, Any] | None:
    """The account an action names, if it is an application; ``None`` when there is no such account.

    Raises:
        ValueError: The names are malformed or disagree, the account is not an application,
            or the realm does not hold applications yet.
    """
    user = _named_account(admin, user_id, username, gate_checked=gate_checked)
    if user is None:
        return None
    why = _why_not_application(admin, user)
    if why:
        raise ValueError(
            f"this account is not an application: {why}. Only the administration function changes such an account"
        )
    return user


def _who(by: Any) -> str | None:
    """Who decided, as the console named them: for the log only."""
    if by is None:
        return None
    if not isinstance(by, str) or len(by) > _BY_LIMIT:
        raise ValueError(f'"by" is a name of at most {_BY_LIMIT} characters')
    return by


def approve_application(
    admin: idp_init.KeycloakAdmin,
    config: idp_init.IdpConfig,
    settings: Settings,
    *,
    user_id: Any,
    username: Any,
    groups: Any = (),
    by: Any = None,
) -> dict[str, Any]:
    """Let the applicant sign in: an address of the account's own, the groups asked for, then the role.

    The role comes last. Until it is given the account still cannot sign in, so an approval
    that fails half-way leaves an application, which can be approved again or rejected.

    Raises:
        ValueError: The account is not an application that can be approved, or a group is not on the list.
    """
    decided_by = _who(by)
    if isinstance(groups, str) or not all(isinstance(group, str) for group in groups):
        raise ValueError("groups must be a list of group names")
    wanted = tuple(dict.fromkeys(groups))
    refused = sorted(set(wanted) - set(settings.groups))
    if refused:
        raise ValueError(f"an approval may add {', '.join(settings.groups) or 'no group'}; not {', '.join(refused)}")
    user = _application(admin, user_id, username)
    if user is None:
        return {"id": user_id, "username": username, "found": False, "approved": False}
    problem = registration.gate_problem(admin, idp_init.REALM)
    if problem:
        # Letting somebody in is not decided on a realm that does not hold the others back.
        raise ValueError(f"no application is approved now: {problem}. Run the initializer first")
    name = str(user["username"])
    problem = registration.login_name_problem(name)
    if problem:
        raise ValueError(f"{name!r} cannot be approved ({problem}); reject it")
    if not user.get("enabled", True):
        raise ValueError(f"{name!r} is disabled; reject it")
    _s, _h, credentials = admin.request("GET", f"/{idp_init.REALM}/users/{user['id']}/credentials")
    if not any(item.get("type") == "password" for item in credentials or []):
        # The form did not take a password: nobody could sign in to this account.
        raise ValueError(f"{name!r} has no password; reject it and let the person apply again")
    email = idp_init.placeholder_email(name)
    holder = idp_init.find_user(admin, config, email)
    if holder is not None and holder["id"] != user["id"]:
        raise ValueError(f"the address of {name!r} already belongs to another account")
    # Nobody holds the address until the next call gives it to this account: whatever the data
    # service has granted to it was left behind by an earlier account of the same login name
    # (or made for nobody). It is taken back first, so the new account starts with what its
    # approval gives it; a failure here leaves an application.
    leftovers = grants.take_back_ownerless([email], by=decided_by)
    pending_actions = [a for a in user.get("requiredActions") or [] if a != idp_init.VERIFY_EMAIL_ACTION]
    admin.request(
        "PUT",
        f"/{idp_init.REALM}/users/{user['id']}",
        # (without "enabled": an applicant disabled since the check above is not switched on by this)
        idp_init.account_update(user, email=email, emailVerified=True, requiredActions=pending_actions),
    )
    for group in wanted:
        group_id = idp_init.ensure_group(admin, config, group)
        admin.request("PUT", f"/{idp_init.REALM}/users/{user['id']}/groups/{group_id}")
    registration.grant_approved(admin, idp_init.REALM, str(user["id"]))
    return {
        "id": str(user["id"]),
        "username": name,
        "email": email,
        "groups": list(wanted),
        "found": True,
        "approved": True,
        "by": decided_by,
        **leftovers.answer(),
        "registration": registration.apply_registration_switch(admin, idp_init.REALM),
    }


def _deletable(admin: idp_init.KeycloakAdmin, settings: Settings, user_id: Any, username: Any) -> dict[str, Any] | None:
    """The application a rejection names, when it may be deleted; ``None`` when there is no such account.

    Raises:
        ValueError: The account is not an application, or it is one that is not deleted here.
    """
    user = _application(admin, user_id, username, gate_checked=True)
    if user is None:
        return None
    kept = _why_kept(admin, settings, user)
    if kept:
        raise ValueError(f"this account is not deleted here: {kept}. Only the administration function deletes it")
    return user


def _require_somebody_approved(admin: idp_init.KeycloakAdmin) -> None:
    if not registration.anybody_approved(admin, idp_init.REALM):
        raise ValueError(f"no account is deleted here: {_ROLE_LOST}. Only the administration function deletes them")


def reject_application(
    admin: idp_init.KeycloakAdmin, settings: Settings, *, user_id: Any, username: Any, by: Any = None
) -> dict[str, Any]:
    """Delete the application. Its login name is free again; nothing remembers the rejection.

    Raises:
        ValueError: The account is not an application.
    """
    decided_by = _who(by)
    user = _application(admin, user_id, username)
    if user is None:
        return {"id": user_id, "username": username, "found": False, "rejected": False}
    kept = _why_kept(admin, settings, user)
    if not kept and not registration.anybody_approved(admin, idp_init.REALM):
        kept = _ROLE_LOST
    if kept:
        raise ValueError(f"this account is not deleted here: {kept}. Only the administration function deletes it")
    admin.request("DELETE", f"/{idp_init.REALM}/users/{user['id']}")
    return {
        "id": str(user["id"]),
        "username": str(user["username"]),
        "found": True,
        "rejected": True,
        "by": decided_by,
        "registration": registration.apply_registration_switch(admin, idp_init.REALM),
    }


def _named_in_a_batch(applications: Any) -> list[tuple[str, str]]:
    """The ``(id, username)`` pairs a batch names, each checked as one rejection checks it.

    Raises:
        ValueError: Not a list of 1 to :data:`BATCH_MOST` applications named by id and login name, or one twice.
    """
    shape = f'"applications" is a list of 1 to {BATCH_MOST} {{"id": ..., "username": ...}}, each once'
    if not isinstance(applications, list) or not 1 <= len(applications) <= BATCH_MOST:
        raise ValueError(shape)
    named: list[tuple[str, str]] = []
    for entry in applications:
        if not isinstance(entry, dict) or set(entry) != {"id", "username"}:
            raise ValueError(shape)
        _named_account_names(entry["id"], entry["username"])
        named.append((entry["id"], entry["username"]))
    if len({user_id for user_id, _name in named}) != len(named):
        raise ValueError(shape)
    return named


def reject_applications(
    admin: idp_init.KeycloakAdmin, settings: Settings, *, applications: Any, by: Any = None
) -> dict[str, Any]:
    """Delete several applications in one call, each exactly as :func:`reject_application` deletes one.

    For an administrator who clears many at once (a page of them in the console). Each named
    account is read and checked on its own: one that is not an application, or that is not
    deleted here, is left as it is and named in ``refused`` with why, and the others go.
    ``notFound`` names those that are gone already. The realm's gate and "somebody holds the
    role" are asked once for the whole call.

    Raises:
        ValueError: The list is malformed, the realm does not hold applications back, or
            nobody holds the role. Nothing is deleted then.
    """
    decided_by = _who(by)
    named = _named_in_a_batch(applications)
    _require_bound(admin)
    _require_somebody_approved(admin)
    rejected: list[dict[str, str]] = []
    gone: list[dict[str, str]] = []
    refused: list[dict[str, str]] = []
    for user_id, username in named:
        try:
            user = _deletable(admin, settings, user_id, username)
        except ValueError as exc:
            refused.append({"id": user_id, "username": username, "why": str(exc)})
            continue
        if user is None:
            gone.append({"id": user_id, "username": username})
            continue
        admin.request("DELETE", f"/{idp_init.REALM}/users/{user['id']}")
        rejected.append({"id": str(user["id"]), "username": str(user["username"])})
    return {
        "rejected": rejected,
        "notFound": gone,
        "refused": refused,
        "by": decided_by,
        "registration": registration.apply_registration_switch(admin, idp_init.REALM),
    }


def _why_not_an_approval(admin: idp_init.KeycloakAdmin, settings: Settings, user: dict[str, Any]) -> str | None:
    """Why the account is not "an application an administrator approved, as the approval left it"; ``None`` when it is.

    Every mark is one the account must positively carry - none is read off something that is
    merely absent - so that an account of another kind is never taken for one:

    * the contact address, which the application page always leaves and no operator action writes;
    * the ``approved`` role (without it the account is still an application: that is rejected);
    * the address an approval gives it, ``<login name>@<realm>.invalid``: an operator who gave
      the account an address of its own (``add-user``) took it over;
    * no group but the ones an approval may give (the deployment's list, which never names an
      administrators' group): an operator who put it elsewhere decides what becomes of it.

    And never the first administrator, whatever the account looks like.
    """
    name = str(user.get("username") or "")
    if settings.first_admin and name == settings.first_admin:
        return "it is the first administrator"
    if registration.is_service_account(user):
        return "it is a client's service account"
    if not registration.contact_of(user):
        return "it did not come in through the application page (it carries no contact address): an operator opened it"
    user_id = str(user["id"])
    if not registration.is_approved(admin, idp_init.REALM, user_id):
        return "it is still an application, or its mark went missing: reject it, or ask an operator"
    if "@" in name or str(user.get("email") or "") != idp_init.placeholder_email(name):
        return "an operator gave it an address of its own after the approval"
    beyond = sorted(set(registration.group_names_of(admin, idp_init.REALM, user_id)) - set(settings.groups))
    if beyond:
        return f"it is in a group an approval cannot give ({', '.join(beyond)})"
    return None


def _leftovers_of_a_login_name(
    admin: idp_init.KeycloakAdmin, config: idp_init.IdpConfig, user_id: str, username: str, by: str | None
) -> grants.TakenBack:
    """Take back what is still granted to an account that is gone.

    Its id, and the address an approval gave its login name - unless another account holds
    that address now: then the grants under it are that account's.
    """
    principals = [user_id]
    name = username.strip().lower()
    if registration.login_name_problem(name) is None:
        address = idp_init.placeholder_email(name)
        if idp_init.find_user(admin, config, address) is None:
            principals.append(address)
    # no account is left whose data domain would lose its owner: everything goes
    return grants.take_back_ownerless(principals, by=by)


def delete_approved_account(
    admin: idp_init.KeycloakAdmin,
    config: idp_init.IdpConfig,
    settings: Settings,
    *,
    user_id: Any,
    username: Any,
    by: Any = None,
) -> dict[str, Any]:
    """Delete an account an administrator approved: the reverse of :func:`approve_application`.

    For the console's "delete this account". The account, its password, its sessions and its
    memberships go; its login name is free again. Only an account that is still what an
    approval left (:func:`_why_not_an_approval`) is deleted here - it may have signed in
    since, that is what an approved account does.

    What the data service granted the account goes first (``grants.py``): the login name can
    be applied for again, and its next holder must not find the grants waiting. While the
    person is the only owner of a data domain nothing is deleted and the answer names the
    domains (``soleOwnerOf``). An account that is gone already has what was left under its
    names taken back all the same.

    Raises:
        ValueError: The names are malformed or disagree, or the account is not an approved application.
        grants.GrantsUnavailable: The grants were not all taken back. The account stays.
    """
    decided_by = _who(by)
    user = _named_account(admin, user_id, username)
    if user is None:
        gone = _leftovers_of_a_login_name(admin, config, user_id, username, decided_by)
        return {"id": user_id, "username": username, "found": False, "deleted": False, **gone.answer()}
    kept = _why_not_an_approval(admin, settings, user)
    if kept:
        raise ValueError(f"this account is not deleted here: {kept}. Only the administration function deletes it")
    taken = grants.take_back(admin, config, [str(user.get("email") or ""), str(user["id"])], by=decided_by)
    if taken.sole_owner_of:
        return {
            "id": str(user["id"]),
            "username": str(user["username"]),
            "found": True,
            "deleted": False,
            "soleOwnerOf": list(taken.sole_owner_of),
        }
    admin.request("DELETE", f"/{idp_init.REALM}/users/{user['id']}")
    return {
        "id": str(user["id"]),
        "username": str(user["username"]),
        "found": True,
        "deleted": True,
        "by": decided_by,
        **taken.answer(),
    }


def check_applications(admin: idp_init.KeycloakAdmin) -> dict[str, Any]:
    """What the schedule runs: apply the rule that opens or closes the form, and count what a person has to look at.

    It changes no account and deletes none, however long an application has waited. The form
    is closed when the gate is not intact (:func:`_unbound`, ``registration.gate_problem``)
    and the answer says why; ``unclassified`` counts the accounts that cannot sign in and
    are not applications. Neither reads an application: what it reads grows with the
    accounts that may sign in (``registration.accounts_apart``), so a realm with very many
    applications is checked as fast as one with none. The form is settled first all the same.
    """
    unbound = _unbound(admin)
    if unbound is not None:
        # "Without the role" means nothing on such a realm: no account is read.
        return {"unclassified": 0, "registration": unbound}
    switch = registration.apply_registration_switch(admin, idp_init.REALM)
    apart = registration.accounts_apart(admin, idp_init.REALM, registration.approved_user_ids(admin, idp_init.REALM))
    return {"unclassified": len(apart.named) + apart.unnamed, "registration": switch}


def set_applications_open(admin: idp_init.KeycloakAdmin, *, is_open: Any) -> dict[str, Any]:
    """An operator's switch: close the form until an operator opens it again, or open it.

    Opening does not override the rule: the form stays closed in a deployment without a
    console, and on a realm whose gate is not intact.

    Raises:
        ValueError: *is_open* is not true or false.
    """
    if not isinstance(is_open, bool):
        raise ValueError('"open" must be true or false')
    registration.set_realm_attributes(
        admin, idp_init.REALM, {registration.ATTRIBUTE_CLOSED: "false" if is_open else "true"}
    )
    return {"registration": registration.apply_registration_switch(admin, idp_init.REALM)}
