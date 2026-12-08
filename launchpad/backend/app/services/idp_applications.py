"""Applications for an account: what the console shows of them and how one is decided.

Somebody without an account applies on the identity provider's own registration page (the
sign-in page's "apply for an account" leads there, `routers/account_applications.py`): a
login name, a password and a contact address. The password is typed at the provider and
never passes through this backend. What that creates is an account that **cannot sign in
anywhere** — not here, not at COA — until an administrator approves it, so an applicant has
no console account, no session and no token while they wait.

The console therefore does not keep applications: it asks the provider for the ones that
wait (`list_pending`) and decides one by asking the provider to (`approve`, `reject`),
through the provider's adapter (`identity_provider.IdentityProvider.applications`; for the
bundled provider that is the identity stack's applications function, which can act on an
account that may not sign in yet and on nothing else). A provider without such a function
has no applications here: the routes answer 404 `applications.not_supported`.

Approving is one decision with two halves, in this order:

1. the provider lets the account sign in (and adds it to the groups the administrator
   chose from the provider's own list);
2. the console account is created for that identity and approved — environments, validity
   and permissions exactly as `PATCH /api/users/{id} {"status": "active", …}` sets them —
   so the person signs in straight away, without a second approval.

If the second half fails after the first succeeded, nothing is lost: the person's first
sign-in creates the usual `pending` account, which an administrator approves in Users.

What an applicant typed (login name, contact address) is text from the Internet. It is
passed on as data, length-bounded, and the contact address is never treated as the
person's e-mail: the provider gives an approved account an address of its own.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import AppError, NotFoundError
from app.models.ledger import User
from app.services import identity_provider, oidc
from app.services import users as users_service
from app.services.identity_provider import (
    ApplicationRefused,
    ApplicationsUnavailable,
    DataGrantsUnavailable,
)

logger = logging.getLogger("launchpad.oidc")

CODE_NOT_SUPPORTED = "applications.not_supported"
CODE_UNAVAILABLE = "applications.unavailable"
# the provider answered; what could not be asked is the data service, about the grants
CODE_DATA_GRANTS_UNAVAILABLE = "applications.data_grants_unavailable"
CODE_NOT_FOUND = "applications.not_found"
CODE_REFUSED = "applications.refused"
CODE_CONFLICT = "applications.console_conflict"
# deleting an account (`delete_identity`)
CODE_IDENTITY_KEPT = "users.identity_kept"
CODE_IDENTITY_OUTDATED = "users.identity_function_outdated"
CODE_SOLE_DATA_OWNER = "users.sole_data_owner"
CODE_DELETE_UNFINISHED = "users.delete_unfinished"
# approving an application through a function that would leave the data service's grants
CODE_FUNCTION_OUTDATED = "applications.function_outdated"

# What became of the account at the provider when its console account is deleted.
IDENTITY_DELETED = "deleted"      # the provider deleted it: it is gone on both sides
IDENTITY_ABSENT = "absent"        # the provider holds no such account any more
IDENTITY_UNMANAGED = "unmanaged"  # accounts at this provider are not the console's to delete
# how a function that does not know the action refuses it (`handler.applications_handler`)
_OUTDATED_REFUSAL = "this function answers"
_DELETE_ACTION = "delete-approved-account"
# The data service grants a person access by the address their token carries, and a login
# name — with it the address — can be used again once its account is deleted. So the
# provider's function has the data service take those grants back in the same step: the
# account's before it is deleted, and whatever is still granted to an address before an
# approval gives it to a new account (`coa/idp/init/grants.py`). The console's one part:
# it says this key on both actions. The key changes nothing there — the grants go whoever
# asks — but an identity function older than the console refuses a key it does not know,
# so this console never has an account deleted or approved by one that would leave them.
_GRANTS_KEY = {"grants": "revoke"}
# how a function that does not know the key refuses it (`handler._application_action`)
_NO_GRANTS_KEY = "does not take grants"
_NAMESPACES_SHOWN = 50

_TEXT_LIMIT = 254
# A page of applications in the console, and the most one request asks for (the
# provider's function answers at most 100 at once, and rejects at most 100 in one call).
PAGE_SIZE = 50
PAGE_MOST = 100
BATCH_MOST = 100
# how a function that answers only the whole list refuses a page (`handler._application_action`)
_NO_PAGING_KEY = "list-applications does not take"
_BATCH_ACTION = "reject-applications"
# How many login names of accounts the provider reports apart are passed on.
_UNCLASSIFIED_SHOWN = 20
_ID_LIMIT = 64


@dataclass(frozen=True)
class Approved:
    """An approved application: the console account, and how many grants the data service
    still had for the address it got (taken back; `None` when the function did not say)."""

    user: User
    data_grants_revoked: int | None


@dataclass(frozen=True)
class IdentityDeleted:
    """What became of an account at the provider (`IDENTITY_*`), and how many of its grants
    in the data service were taken back with it (`None` when the function did not say)."""

    identity: str
    data_grants_revoked: int | None = None


def _grants_revoked(answer: dict[str, Any]) -> int | None:
    count = answer.get("grantsRevoked")
    return count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None


def supported(settings: Settings | None = None) -> bool:
    """Whether people can apply for an account here: unified sign-in is on and the
    provider's adapter has applications to decide."""
    current = settings or get_settings()
    if not current.oidc_issuer:
        return False
    return identity_provider.current(current).registration_request(current) is not None


def offered(settings: Settings | None = None) -> bool:
    """Whether the sign-in page should offer "apply for an account": applications are
    supported, and the provider did not last say that its registration page is closed.

    Asks nobody (the status route is public and must not make the backend call out): it
    reads what the provider last said about itself, which `OfferWatch` keeps no older than
    its interval while the provider answers. Before this process has heard from the
    provider the offer stands — the provider's own page then says if it is closed."""
    current = settings or get_settings()
    if not supported(current):
        return False
    known = oidc.known_provider(current)
    return known is None or "create" in known.prompt_values_supported


def refresh_offer(settings: Settings | None = None) -> bool:
    """One pass of `OfferWatch`: ask the provider what it says about itself now. False when
    it could not be asked — what it last said then stays (an outage is no reason to change
    the sign-in page, and the status route never waits for the provider)."""
    return oidc.reread_provider(settings or get_settings()) is not None


class OfferWatch:
    """Keeps the sign-in page's "apply for an account" in step with the provider, on a
    daemon thread of the hub process.

    The provider opens and closes its registration page on its own (an operator, a provider
    that no longer holds unapproved accounts back, the identity stack being finished after the
    console started), and somebody who only wants to apply starts no sign-in — so the start
    of a sign-in cannot be the only moment the provider is asked. The first pass runs at once: a
    restarted process knows nothing."""

    # the longest the sign-in page lags behind the provider while it answers
    INTERVAL_S = 60.0

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, settings: Settings) -> bool:
        if not supported(settings) or self._thread is not None:
            return False
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(settings, self._stop), name="idp-offer-watch", daemon=True
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        """Stop, and wait for a pass under way (it is one bounded request)."""
        thread, self._thread = self._thread, None
        self._stop.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=15)

    def _run(self, settings: Settings, stop: threading.Event) -> None:
        answered: bool | None = None
        while True:
            try:
                now = refresh_offer(settings)
                if now is not answered and (answered is not None or not now):
                    logger.warning(
                        "applications: the provider %s; the sign-in page %s",
                        "answers again" if now else "cannot be asked about its registration page",
                        "follows it again" if now else "keeps what it last said",
                    )
                answered = now
            except Exception:  # noqa: BLE001 — the watch must outlive one bad pass
                logger.exception("applications: asking the provider about its page failed")
            if stop.wait(self.INTERVAL_S):
                return


watch = OfferWatch()


def _require_supported(settings: Settings) -> None:
    if not supported(settings):
        raise AppError(
            CODE_NOT_SUPPORTED,
            "This identity provider has no account applications to decide in the console",
            status_code=404,
        )


def _ask(
    payload: dict[str, Any], settings: Settings, client: Any, *, outdated: str | None = None
) -> dict[str, Any]:
    try:
        return identity_provider.current(settings).applications(payload, settings, client=client)
    except ApplicationRefused as exc:
        if outdated and _NO_GRANTS_KEY in str(exc):
            raise AppError(
                outdated,
                "The identity provider's applications function is older than this console: it "
                "would leave the data service's grants of an earlier account of this login "
                "name to the new one. Update the identity stack, then decide again. Nothing "
                "was changed",
                status_code=409,
            ) from None
        raise AppError(CODE_REFUSED, str(exc), status_code=409) from None
    except DataGrantsUnavailable:
        # Not the provider's outage: it answered, and would not let anybody in without
        # having the data service take back what is granted to the address. Said apart, so
        # that the administrator looks at the right service — it is also what every
        # approval reads for the minutes of an upgrade in which the identity stack is
        # updated and the data service's stacks are not yet.
        raise AppError(
            CODE_DATA_GRANTS_UNAVAILABLE,
            "The data service's grants cannot be asked about right now (the data service is "
            "being updated or is temporarily unavailable): nothing was changed. Try again later",
            status_code=503,
        ) from None
    except ApplicationsUnavailable:
        raise AppError(
            CODE_UNAVAILABLE,
            "The identity provider's applications could not be reached; try again",
            status_code=503,
        ) from None


def _text(value: Any) -> str:
    """Something an applicant typed, as inert text: one line, bounded."""
    if not isinstance(value, str):
        return ""
    return "".join(char for char in value if char.isprintable())[:_TEXT_LIMIT]


def _item(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    problem = raw.get("problem")
    return {
        "id": raw["id"][:_ID_LIMIT],
        "username": _text(raw.get("username")),
        # what the applicant typed as their address: a contact detail, never the account's
        "contact_email": _text(raw.get("contactEmail")),
        "applied_at": raw.get("appliedAt") if isinstance(raw.get("appliedAt"), str) else None,
        "source": _text(raw.get("source")) or None,
        # False: the login name is outside the rule or reserved — it can only be rejected
        "approvable": problem is None,
        "problem": _text(problem) or None,
    }


def _list(payload: dict[str, Any], settings: Settings, client: Any) -> dict[str, Any]:
    """`list-applications` with paging or an id. A function older than this console
    answers only the whole list and refuses either key: 409, update the identity stack."""
    try:
        return _ask({"action": "list-applications", **payload}, settings, client)
    except AppError as exc:
        if exc.code == CODE_REFUSED and _NO_PAGING_KEY in exc.message:
            raise AppError(
                CODE_FUNCTION_OUTDATED,
                "The identity provider's applications function is older than this console: it "
                "reads every application at once and answers no page of them. Update the "
                "identity stack, then reload. Nothing was changed",
                status_code=409,
            ) from None
        raise


def list_pending(
    settings: Settings | None = None,
    *,
    offset: int = 0,
    limit: int = PAGE_SIZE,
    q: str | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """One page of the applications that wait, by login name (`offset`, `limit`; `q` keeps
    the login names that contain it), how many wait in all, the groups an approval may
    add, and whether the provider's registration page is open. The provider pages and
    counts them itself, so a page costs the same however many wait."""
    current = settings or get_settings()
    _require_supported(current)
    payload: dict[str, Any] = {"first": offset, "max": limit}
    if q:
        payload["search"] = q
    answer = _list(payload, current, client)
    raw_items = answer.get("applications")
    items = [item for item in map(_item, raw_items if isinstance(raw_items, list) else []) if item]
    groups = answer.get("groups")
    registration = answer.get("registration")
    registration = registration if isinstance(registration, dict) else {}
    # Accounts at the provider that cannot sign in and are not applications (an approval that
    # stopped half-way, an account whose mark went missing). Nothing here can act on them —
    # only an operator can — so the administrator is told their login names, nothing more.
    raw_other = answer.get("unclassified")
    other = [
        name
        for name in (
            _text(entry.get("username")) if isinstance(entry, dict) else ""
            for entry in (raw_other if isinstance(raw_other, list) else [])
        )
        if name
    ]
    total, unclassified_total = answer.get("total"), answer.get("unclassifiedTotal")
    return {
        "items": items,
        "total": total if _count(total) else len(items),
        "offset": offset,
        "limit": limit,
        "unclassified": other[:_UNCLASSIFIED_SHOWN],
        "unclassified_total": unclassified_total if _count(unclassified_total) else len(other),
        "groups": [g for g in groups if isinstance(g, str)] if isinstance(groups, list) else [],
        "registration": {
            "open": registration.get("open") is True,
            "reason": _text(registration.get("reason")) or None,
        },
    }


def _count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _raw_application(application_id: str, settings: Settings, client: Any) -> dict[str, Any]:
    """The application as the provider describes it now, asked for by its id alone; 404
    when it is not waiting any more."""
    answer = _list({"id": application_id}, settings, client)
    raw_items = answer.get("applications")
    for raw in raw_items if isinstance(raw_items, list) else []:
        if isinstance(raw, dict) and raw.get("id") == application_id:
            return raw
    raise NotFoundError(
        CODE_NOT_FOUND, "This application is not waiting any more; reload the list"
    )


def approve(
    db: Session,
    application_id: str,
    *,
    groups: list[str],
    approval: dict[str, Any],
    decided_by: str,
    settings: Settings | None = None,
    client: Any = None,
) -> Approved:
    """Let the applicant sign in and give them their console account; returns that account.

    `approval` is what an approval in Users takes besides the status (`workspaces`,
    `extend_days`, `expires_at`, `permissions`), applied by the same `apply_patch`.

    The account starts with what this approval gives it and nothing else: what the data
    service still had granted to the address the account gets — left by an earlier account
    of the same login name — is taken back by the provider's function before it lets the
    applicant in, and `data_grants_revoked` says how many grants that was (`None`: the
    function did not say — there is no data service for it to ask). An identity function older
    than the console would leave them: 409 `applications.function_outdated`, nobody approved.
    """
    current = settings or get_settings()
    _require_supported(current)
    raw = _raw_application(application_id, current, client)
    username, email = raw.get("username"), raw.get("email")
    approvable = raw.get("problem") is None and isinstance(username, str) and isinstance(email, str)
    if not approvable:
        raise AppError(
            CODE_REFUSED,
            "This application cannot be approved (its login name is reserved or outside "
            "the rule); reject it",
            status_code=409,
        )
    # The console's own side first: an account of another identity under the address this
    # one will get would refuse the person's first sign-in. Nothing has changed yet.
    existing = users_service.find_by_identity(db, current.oidc_issuer, application_id)
    holder = users_service.find_by_email(db, users_service.normalize_email(email))
    if holder is not None and (existing is None or holder.id != existing.id):
        raise AppError(
            CODE_CONFLICT,
            f"The console account {holder.username} already uses this login name's "
            "address (an earlier account of the same name); delete it in Users first",
            status_code=409,
        )
    answer = _ask(
        {
            "action": "approve-application",
            "id": application_id,
            "username": username,
            "groups": groups,
            "by": decided_by[:64],
            **_GRANTS_KEY,
        },
        current,
        client,
        outdated=CODE_FUNCTION_OUTDATED,
    )
    if answer.get("approved") is not True or not isinstance(answer.get("email"), str):
        raise NotFoundError(
            CODE_NOT_FOUND, "This application is not waiting any more; reload the list"
        )
    logger.info("applications: approved at the provider, id=%s by=%s", application_id, decided_by)
    user = users_service.account_for_approved_application(
        db,
        issuer=current.oidc_issuer,
        subject=application_id,
        email=answer["email"],
        preferred_username=answer.get("username"),
        settings=current,
    )
    users_service.apply_patch(
        db, user, {**approval, "status": users_service.STATUS_ACTIVE}, current
    )
    return Approved(user, _grants_revoked(answer))


def reject(
    application_id: str,
    *,
    decided_by: str,
    settings: Settings | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Delete the application at the provider. Its login name is free again."""
    current = settings or get_settings()
    _require_supported(current)
    raw = _raw_application(application_id, current, client)
    answer = _ask(
        {
            "action": "reject-application",
            "id": application_id,
            "username": raw.get("username"),
            "by": decided_by[:64],
        },
        current,
        client,
    )
    logger.info("applications: rejected, id=%s by=%s", application_id, decided_by)
    return {"ok": True, "rejected": answer.get("rejected") is True}


def reject_many(
    applications: list[dict[str, str]],
    *,
    decided_by: str,
    settings: Settings | None = None,
    client: Any = None,
) -> dict[str, Any]:
    """Delete several applications at the provider in one call (`{id, username}` each, as
    the page listed them). The provider checks each as it checks one rejection and leaves
    the ones it may not delete: the answer names them with why, and those gone already."""
    current = settings or get_settings()
    _require_supported(current)
    try:
        answer = _ask(
            {
                "action": "reject-applications",
                "applications": [{"id": a["id"], "username": a["username"]} for a in applications],
                "by": decided_by[:64],
            },
            current,
            client,
        )
    except AppError as exc:
        if exc.code == CODE_REFUSED and exc.message.startswith(_OUTDATED_REFUSAL) and (
            _BATCH_ACTION not in exc.message
        ):
            raise AppError(
                CODE_FUNCTION_OUTDATED,
                "The identity provider's applications function does not reject several "
                "applications at once yet: update the identity stack, or reject them one by "
                "one. Nothing was changed",
                status_code=409,
            ) from None
        raise

    def named(key: str) -> list[dict[str, Any]]:
        raw = answer.get(key)
        listed = raw if isinstance(raw, list) else []
        entries = [entry for entry in listed if isinstance(entry, dict)]
        return [
            {
                "id": _text(entry.get("id"))[:_ID_LIMIT],
                "username": _text(entry.get("username")),
                **({"why": _text(entry.get("why"))} if key == "refused" else {}),
            }
            for entry in entries
        ]

    result = {
        "rejected": named("rejected"),
        "not_found": named("notFound"),
        "refused": named("refused"),
    }
    logger.info(
        "applications: rejected %d at once, by=%s (not found %d, kept %d)",
        len(result["rejected"]), decided_by, len(result["not_found"]), len(result["refused"]),
    )
    return result


def _login_name(user: User, settings: Settings, client: Any) -> str:
    """The account's login name at the provider, as far as the console can tell — the
    provider's function wants the account named twice, by its id and by its login name.

    The console keeps no login name: its own user name is made unique here
    (`users.derive_username`) and can differ. So, in this order: what the provider's
    directory says for the account's address, when that is this very account; for an
    account an approval let in, the local part of the address the provider made up for it
    (`<login name>@….invalid`, a domain no mailbox can have); else the console's user
    name. A wrong guess deletes nothing — the function refuses names that do not belong
    together."""
    standing = identity_provider.current(settings).standing(user.email, settings, client=client)
    if standing is not None and standing.username and standing.subject == user.idp_subject:
        return standing.username
    local = (user.email or "").partition("@")[0]
    if local and not users_service.has_mailbox(user.email):
        return local
    return user.username


def delete_identity(
    user: User,
    *,
    decided_by: str,
    settings: Settings | None = None,
    client: Any = None,
) -> IdentityDeleted:
    """Delete `user`'s account at the identity provider, for the deletion of the console
    account that follows. Returns what became of it (`IDENTITY_*`); raises when the
    provider's account stays — the caller then deletes nothing.

    The account's grants in the data service go with it, first: the function has the
    data service take them back before it deletes the account, so the login name is free
    again without them, and the answer says how many there were. While the person is the
    only owner of a data domain the function deletes nothing and names the domains: 409
    `users.sole_data_owner` — the domain is handed to somebody else, or deleted, in the data
    service first. A function that did not finish — it could not be reached, the data
    service did not take every grant back, the provider did not delete the account after
    they went — is 503 `users.delete_unfinished`: the console account stays, some or all of
    the grants may be gone already, and deleting again finishes it. Never answer that with
    "nothing was changed". An account that is gone at the
    provider already has what was left under its names taken back all the same.

    The provider's function deletes only what an approval let in and nobody changed since
    (`coa/idp/init/applications.py` `delete_approved_account`). An account an operator
    opened, an administrator by the provider's group, the first administrator: refused
    there, 409 `users.identity_kept` here with the function's own sentence — the console
    account stays and can be disabled. A function that does not know the action yet (the
    identity stack is older than the console) is 409 `users.identity_function_outdated`; a
    function that did not finish 503 `users.delete_unfinished` (below).

    `IDENTITY_UNMANAGED` — nothing was asked: the provider has no applications function
    (another provider, or none configured), or the account is not an identity of the
    configured provider. Only the console account goes; whoever holds the identity there
    can sign in again and is then a new pending account, which is what the caller says.
    """
    current = settings or get_settings()
    if (
        not supported(current)
        or not user.idp_subject
        or user.idp_issuer != current.oidc_issuer
    ):
        return IdentityDeleted(IDENTITY_UNMANAGED)
    try:
        answer = identity_provider.current(current).applications(
            {
                "action": _DELETE_ACTION,
                "id": user.idp_subject,
                "username": _login_name(user, current, client),
                "by": decided_by[:64],
                **_GRANTS_KEY,
            },
            current,
            client=client,
        )
    except ApplicationRefused as exc:
        reason = str(exc)
        if _NO_GRANTS_KEY in reason:
            raise AppError(
                CODE_IDENTITY_OUTDATED,
                "The identity provider's applications function is older than this console: it "
                "would delete the account and leave its grants in the data service to whoever "
                "applies under the login name next. Update the identity stack, then delete the "
                "account again. Nothing was deleted",
                {"user_id": user.id},
                status_code=409,
            ) from None
        if reason.startswith(_OUTDATED_REFUSAL) and _DELETE_ACTION not in reason:
            raise AppError(
                CODE_IDENTITY_OUTDATED,
                "The identity provider's applications function does not delete accounts yet; "
                "update the identity stack, then delete the account again. Nothing was deleted",
                {"user_id": user.id},
                status_code=409,
            ) from None
        raise AppError(
            CODE_IDENTITY_KEPT,
            "The identity provider did not delete this account, so the console account was "
            "kept as well; disable it instead, or have an operator delete it at the provider",
            {"user_id": user.id, "reason": reason},
            status_code=409,
        ) from None
    except ApplicationsUnavailable:
        raise _unfinished(user) from None
    revoked = _grants_revoked(answer)
    sole = answer.get("soleOwnerOf")
    if answer.get("deleted") is not True and isinstance(sole, list) and sole:
        namespaces = [_text(namespace) for namespace in sole[:_NAMESPACES_SHOWN]]
        raise AppError(
            CODE_SOLE_DATA_OWNER,
            "This person is the only owner of a data domain, so the account was kept: give "
            "each of these data domains another owner, or delete it, in the data service "
            "first, then delete the account again. Nothing was changed",
            {"user_id": user.id, "namespaces": namespaces, "total": len(sole)},
            status_code=409,
        )
    if answer.get("deleted") is True:
        logger.info(
            "applications: account deleted at the provider, user_id=%s by=%s "
            "data_grants_revoked=%s", user.id, decided_by, revoked,
        )
        return IdentityDeleted(IDENTITY_DELETED, revoked)
    if answer.get("found") is False:
        return IdentityDeleted(IDENTITY_ABSENT, revoked)
    # neither deleted nor absent: not an answer this console knows — nothing is assumed
    raise _unfinished(user)


def _unfinished(user: User) -> AppError:
    """The function did not say that it finished. The console account stays — and nothing
    more can be promised: the function takes the grants back before it deletes the account,
    so a function that failed, was cut off or timed out may have taken some or all of them
    back (and, when only its answer was lost, deleted the account). "Nothing was changed"
    would be untrue; what is true is that deleting again finishes it."""
    return AppError(
        CODE_DELETE_UNFINISHED,
        "The identity provider's function did not finish, so the console account was kept. "
        "What it had already done stays done: this person's grants in the data service may "
        "have been taken back, in part or in full. Delete the account again to finish; if it "
        "is to stay after all, check its roles in the data service and grant again what is "
        "missing",
        {"user_id": user.id},
        status_code=503,
    )
