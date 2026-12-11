# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Account applications: what the realm needs so that a person can ask for an account themselves.

A person opens the realm's own registration page, chooses a login name and a password and
leaves a contact address. That creates an account which **cannot sign in anywhere**: it
carries no ``approved`` role, and the realm's sign-in flow refuses, for every client, an
account without it. An administrator of the console approves the application (through the
applications function, ``applications.py``), which is what grants the role.

**What an application is** is decided by what the account carries, never by what it lacks
alone (:func:`not_an_application`, :func:`accounts_apart`). The role being absent says
only "this account cannot sign in"; it also is absent when the role was deleted, when the
account was opened before the role existed, or for the moment between creating the role
and handing it out. An application is an account that, all at once, has no role, has **no
e-mail address** (only an administrator can write one: every account an operator opens has
one), carries the **contact address** the registration page always leaves and no operator
path ever writes, and is in **no group**. Every other account without the role is reported
to the operator and is never listed, approved or rejected as an application.

What holds an unapproved account back:

1. the sign-in flow (``BROWSER_FLOWS``) ends in "deny" for an account **without the role**,
   after the password and after an existing session's cookie alike, so no code and no token
   is issued through any client; the registration flow (``REGISTRATION_FLOWS``) ends in
   "deny" for everybody, so registering does not sign the applicant in;
2. the same flow ends in "deny" for an account **without an e-mail address**, as a step of
   its own that does not read the role. Measured: Keycloak's role condition does not match
   when the role it names does not exist, so with the role deleted step 1 lets everybody
   through; an application has no address (the one typed on the form is kept as the contact
   attribute, never as ``email``) and is still refused by this step;
3. outside the realm, for a token issued although both steps are gone (the realm bound to
   another flow by hand): the entry refuses a token without an e-mail address on both of
   its authenticated paths, the MCP runtime refuses one too, and so do the console and the
   API verifier. The question service is reached through those only;
4. it is in no group and nothing is granted to it.

Both steps and the role are compared with what they must be by every run of the initializer
and, between runs, every time the applications function opens or closes the registration
page (its schedule: every 15 minutes): a gate that is not intact closes the page, and the
scheduled run reports it (:func:`gate_problem`).

That an administrator has to approve is the only rule. Nothing counts the applications that
wait and nothing deletes one for its age: an application waits until an administrator
approves or rejects it. The page is closed by an operator (``set-applications``), never by
a number.

Everything here goes through the Admin REST API with authenticators Keycloak ships; there is
no custom provider and nothing is added to the image. Standard library only, and no import
of ``idp_init`` (which imports this module): every function takes the Admin client and the
realm's name.

Measured against Keycloak 26.8.2: with "verify e-mail" on, the registration form asks for
no password at all unless the password action carries ``always_set_password_on_register_form``
(the account would then be created without one). The option is marked deprecated by the
vendor; the local gate checks that the form has the password fields.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# The realm role an account needs to finish signing in. Granted when an operator opens the
# account (add-user, the first administrator) and when an application is approved; never by
# default, never through a group.
APPROVED_ROLE = "approved"
APPROVED_ROLE_DESCRIPTION = "May sign in: opened by an operator, or an application an administrator approved"

# Two names per flow: a flow that is bound cannot be deleted or rebuilt in place, so a flow
# whose shape is not the one below is replaced by building the other name, binding it and
# deleting the first.
BROWSER_FLOWS = ("platform-browser", "platform-browser-b")
REGISTRATION_FLOWS = ("platform-registration", "platform-registration-b")

# What the applicant typed as their address. A contact detail for the administrator who
# decides, not an identity: it is not unique, not verified, and never the account's ``email``.
CONTACT_ATTRIBUTE = "contactEmail"

# Message keys of this module (realm localization), and the built-in keys it rewords.
MESSAGE_PENDING = "applicationPendingMessage"
MESSAGE_SUBMITTED = "applicationSubmittedMessage"
MESSAGE_LOGIN_NAME_HELP = "applicationLoginNameHelp"
MESSAGE_CONTACT_LABEL = "applicationContactEmail"
MESSAGE_CONTACT_HELP = "applicationContactEmailHelp"
# What the account page shows in the e-mail field of an account without a mailbox (the
# account theme's script names this key; the made-up address itself is never shown).
MESSAGE_NO_EMAIL = "accountNoEmailSet"

LOCALES = ("zh-CN", "en")
DEFAULT_LOCALE = "zh-CN"
# The built-in keys for a sign-in refused for its credentials: a wrong name or password, and the
# two lock-outs Keycloak words the same so that they tell nobody which login names exist.
SIGN_IN_REFUSED = ("invalidUserMessage", "accountTemporarilyDisabledMessage", "accountPermanentlyDisabledMessage")
# The sign-in page's own words: its title, and the product's introduction beside the card
# (keycloak/themes/platform/login/platform-hero.ftl). The introduction is the console's
# (launchpad/frontend/src/locales, auth.v2.heroTitle, heroBody and steps): the two are the same
# words, and idp/tests/test_login_theme.py fails when one side changes alone.
SIGN_IN_PAGE: dict[str, dict[str, str]] = {
    "zh-CN": {
        "loginAccountTitle": "登录",
        "doLogIn": "登录",
        "lpHeroTitle": "在 Amazon Bedrock AgentCore 上构建、运行和评估 Agent",
        "lpHeroBody": "一个控制台覆盖 Agent 全生命周期：从需求到部署、观测和持续评估，全部运行在你自己的 AWS 账户中。",
        "lpStepCreateTitle": "创建",
        "lpStepCreateBody": "Claude Agent SDK、托管 Harness 或自带代码。",
        "lpStepDeployTitle": "部署",
        "lpStepDeployBody": "统一管道构建并部署到 AgentCore Runtime 或 Harness。",
        "lpStepInvokeTitle": "调用",
        "lpStepInvokeBody": "在控制台对话，或让程序以你本人的身份调用 /v1 接口。",
        "lpStepObserveTitle": "观测与评估",
        "lpStepObserveBody": "链路追踪、Token 用量、评估任务和 A/B 实验。",
    },
    "en": {
        "loginAccountTitle": "Sign in",
        "doLogIn": "Sign in",
        "lpHeroTitle": "Build, run and evaluate agents on Amazon Bedrock AgentCore",
        "lpHeroBody": "One console for the whole agent lifecycle — from a requirement to a deployed, observed and "
        "continuously evaluated agent in your own AWS account.",
        "lpStepCreateTitle": "Create",
        "lpStepCreateBody": "Claude Agent SDK, managed Harness or your own code.",
        "lpStepDeployTitle": "Deploy",
        "lpStepDeployBody": "One pipeline builds and deploys to AgentCore Runtime or Harness.",
        "lpStepInvokeTitle": "Invoke",
        "lpStepInvokeBody": "Chat in the console, or call the /v1 API from a program as yourself.",
        "lpStepObserveTitle": "Observe & evaluate",
        "lpStepObserveBody": "Traces, token usage, evaluation runs and A/B experiments.",
    },
}
MESSAGES: dict[str, dict[str, str]] = {
    "zh-CN": {
        **SIGN_IN_PAGE["zh-CN"],
        MESSAGE_SUBMITTED: "申请已提交。管理员批准之后，请回到控制台，用刚才的登录名和密码登录；"
        "在此之前这个账户不能登录。",
        MESSAGE_PENDING: "这个账户正在等待管理员批准，批准之前不能登录。",
        MESSAGE_LOGIN_NAME_HELP: "3 到 32 位：小写字母或数字开头，之后可用小写字母、数字、点、下划线、连字符。"
        "提交之后不能修改。",
        MESSAGE_CONTACT_LABEL: "邮箱",
        MESSAGE_CONTACT_HELP: "只给审批的管理员看，用来确认你是谁；不用于登录，也不会收到邮件。",
        MESSAGE_NO_EMAIL: "未设置邮箱",
        "registerTitle": "申请账户",
        "doRegister": "申请账户",
        "noAccount": "还没有账户？",
        "username": "登录名",
        "usernameOrEmail": "登录名或邮箱",
        # One sentence for "taken" whatever holds the name; it says nothing about addresses.
        "usernameExistsMessage": "这个登录名不能用，请换一个。",
        "registrationNotAllowedMessage": "现在不接受新的账户申请，请联系管理员。",
        # The heading of every notice page; the built-in one apologises, which is the wrong
        # tone for "your application was received".
        "errorTitle": "提示",
        "backToApplication": "« 返回控制台",
        # A sign-in refused for its credentials. A rejected application is deleted, so its login
        # name reads like any name nobody has: the sentence says what may have happened to
        # everybody who gets it, and so says nothing about one login name. The two lock-outs
        # are worded like a wrong password by Keycloak itself, on purpose: they stay the same
        # sentence (``SIGN_IN_REFUSED``).
        **dict.fromkeys(
            SIGN_IN_REFUSED,
            "登录名或密码不正确。如果你申请过账户但登录不了，申请可能没有通过：请联系管理员确认，也可以重新申请。",
        ),
        # It is a login name on every page (the built-in texts say 用户名).
        "missingUsernameMessage": "请输入登录名。",
        "invalidUsernameMessage": "登录名不正确。",
        "invalidUsernameOrEmailMessage": "登录名或邮箱不正确。",
        # The password's two rules, each as one plain sentence (the form shows the first under
        # the field as soon as it is left).
        "invalidPasswordMinLengthMessage": "密码至少要 {0} 位。",
        "invalidPasswordNotUsernameMessage": "密码不能和登录名相同。",
    },
    "en": {
        **SIGN_IN_PAGE["en"],
        MESSAGE_SUBMITTED: "Your application was received. Once an administrator has approved it, go back to the "
        "console and sign in with the login name and password you just chose; until then this account cannot "
        "sign in.",
        MESSAGE_PENDING: "This account is waiting for an administrator's approval and cannot sign in yet.",
        MESSAGE_LOGIN_NAME_HELP: "3 to 32 characters: a lower-case letter or a digit, then lower-case letters, "
        "digits, '.', '_' or '-'. It cannot be changed afterwards.",
        MESSAGE_CONTACT_LABEL: "E-mail",
        MESSAGE_CONTACT_HELP: "Shown to the administrator who decides, to tell who you are; not used to sign in, "
        "and nothing is sent to it.",
        MESSAGE_NO_EMAIL: "No e-mail set",
        "registerTitle": "Apply for an account",
        "doRegister": "Apply for an account",
        "noAccount": "No account yet?",
        "username": "Login name",
        "usernameOrEmail": "Login name or e-mail",
        "usernameExistsMessage": "This login name is not available. Choose another.",
        "registrationNotAllowedMessage": "No new applications are accepted at the moment. Ask an administrator.",
        "errorTitle": "Notice",
        "backToApplication": "« Back to the console",
        **dict.fromkeys(
            SIGN_IN_REFUSED,
            "The login name or the password is not correct. If you applied for an account and cannot sign in, "
            "the application may have been declined: ask an administrator, or apply again.",
        ),
        "missingUsernameMessage": "Enter the login name.",
        "invalidUsernameMessage": "The login name is not correct.",
        "invalidUsernameOrEmailMessage": "The login name or the e-mail is not correct.",
        "invalidPasswordMinLengthMessage": "The password must be at least {0} characters long.",
        "invalidPasswordNotUsernameMessage": "The password must not be the login name.",
    },
}

# Login names nobody may apply for: names that read as an authority or as a part of the
# system. The entry refuses them on the form (entry/src/coa_entry/bundled_idp.py holds the
# same list; a contract test keeps the two equal) and an application under one of them can
# never be approved. Exact names, compared lower-case.
RESERVED_LOGIN_NAMES = frozenset(
    {
        "admin",
        "administrator",
        "admins",
        "local-admin",
        "localadmin",
        "root",
        "superuser",
        "sysadmin",
        "system",
        "service",
        "support",
        "security",
        "operator",
        "operations",
        "ops",
        "owner",
        "platform",
        "launchpad",
        "coa",
        "keycloak",
        "console",
        "idp",
        "api",
        "enduser-smoke",
        "smoke",
        "test",
        "guest",
        "anonymous",
        "nobody",
        "everyone",
        "null",
        "undefined",
        "postmaster",
        "webmaster",
        "hostmaster",
        "noreply",
        "no-reply",
    }
)
# Prefixes nobody may apply under: Keycloak names the service accounts of clients this way.
RESERVED_LOGIN_PREFIXES = ("service-account-",)
# A login name that contains one of these reads as an authority too ("admin2", "it-support",
# "launchpad-admin"). Wider than it needs to be on purpose: somebody whose own name contains
# one is opened an account by an operator (add-user does not apply this list).
RESERVED_LOGIN_FRAGMENTS = ("admin", "root", "support", "security", "sysop", "helpdesk", "official", "launchpad")
# The form of a login name (the same rule as ``idp_init._USERNAME``; add-user applies it too).
LOGIN_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}")
# The same rule as an HTML ``pattern`` for the application form's field, and its longest length. The "-" is
# escaped: a browser compiles the attribute in a mode where a bare one inside a class is a syntax error,
# and a pattern that does not compile is ignored whole.
LOGIN_NAME_HTML_PATTERN = r"[a-z0-9][a-z0-9._\-]{2,31}"
LOGIN_NAME_MAX_LENGTH = 32

# Realm attributes this module keeps (Keycloak stores unknown realm attributes as they are).
#   whether the deployment has a console in which applications are decided: without one
#   nobody could approve, and the form stays closed;
ATTRIBUTE_ENABLED = "platform.applications.enabled"
#   an operator's switch (set-applications): closed until an operator opens it again.
ATTRIBUTE_CLOSED = "platform.applications.closed"

_PAGE = 200

# What the Admin API is asked for (its answers measured on the image, 26.8.2). With ``exact=false``
# the values of ``email``, ``username`` and of a ``q`` attribute match as a part of the stored
# value, case-insensitively; without it a ``q`` attribute has to match whole.
#   the accounts shaped like an application: no verified address, and a contact address (the
#   realm's profile takes nothing but an e-mail address there, so it always has an "@");
APPLICATION_SHAPED = {"emailVerified": "false", "q": f"{CONTACT_ATTRIBUTE}:@", "exact": "false"}
#   the accounts with an address, and those with one marked verified: only an administrator's
#   path writes either, so they are as many as the accounts that may sign in.
WITH_ADDRESS = ({"email": "@", "exact": "false"}, {"emailVerified": "true"})


def login_name_problem(name: Any) -> str | None:
    """Why *name* cannot be the login name of an application, or ``None`` when it can."""
    if not isinstance(name, str) or not LOGIN_NAME.fullmatch(name):
        return "a login name is 3 to 32 characters: a lower-case letter or a digit, then a-z, 0-9, '.', '_' or '-'"
    if (
        name in RESERVED_LOGIN_NAMES
        or name.startswith(RESERVED_LOGIN_PREFIXES)
        or any(fragment in name for fragment in RESERVED_LOGIN_FRAGMENTS)
    ):
        return "this login name is reserved"
    return None


# ── the role ─────────────────────────────────────────────────────────────────


def ensure_approved_role(admin: Any, realm: str) -> dict[str, Any]:
    """Create the role if it is missing, and make sure nobody gets it without being given it.

    A role can also reach an account through the realm's default role (every new account
    has it, a self-registered one included) or through a group. Both are checked on every
    run: the role is taken out of the default role's composites and off every group.
    """
    status, _h, role = admin.request("GET", f"/{realm}/roles/{APPROVED_ROLE}", allow=(404,))
    if status == 404:
        admin.request("POST", f"/{realm}/roles", {"name": APPROVED_ROLE, "description": APPROVED_ROLE_DESCRIPTION})
        _s, _h, role = admin.request("GET", f"/{realm}/roles/{APPROVED_ROLE}")
    role_ref = {"id": role["id"], "name": role["name"]}

    _s, _h, representation = admin.request("GET", f"/{realm}")
    default_role = (representation or {}).get("defaultRole") or {}
    if default_role.get("id"):
        composites_path = f"/{realm}/roles-by-id/{default_role['id']}/composites"
        _s, _h, composites = admin.request("GET", composites_path)
        if any(item.get("name") == APPROVED_ROLE and not item.get("clientRole") for item in composites or []):
            admin.request("DELETE", composites_path, [role_ref])

    _s, _h, groups = admin.request("GET", f"/{realm}/groups", query={"max": "1000"})
    for group in groups or []:
        mapping_path = f"/{realm}/groups/{group['id']}/role-mappings/realm"
        _s, _h, mapped = admin.request("GET", mapping_path)
        if any(item.get("name") == APPROVED_ROLE for item in mapped or []):
            admin.request("DELETE", mapping_path, [role_ref])

    # No default group either: a self-registered account would join it.
    _s, _h, defaults = admin.request("GET", f"/{realm}/default-groups")
    for group in defaults or []:
        admin.request("DELETE", f"/{realm}/default-groups/{group['id']}")
    return dict(role)


def _role_reference(admin: Any, realm: str) -> dict[str, Any]:
    _s, _h, role = admin.request("GET", f"/{realm}/roles/{APPROVED_ROLE}")
    return {"id": role["id"], "name": role["name"]}


def is_approved(admin: Any, realm: str, user_id: str) -> bool:
    """Whether the account holds the role itself (the only way this module ever gives it)."""
    _s, _h, mapped = admin.request("GET", f"/{realm}/users/{user_id}/role-mappings/realm")
    return any(item.get("name") == APPROVED_ROLE for item in mapped or [])


def grant_approved(admin: Any, realm: str, user_id: str) -> None:
    """Give the account the role: from now on it can finish signing in."""
    admin.request("POST", f"/{realm}/users/{user_id}/role-mappings/realm", [_role_reference(admin, realm)])


def _every(admin: Any, path: str, query: dict[str, str]) -> list[dict[str, Any]]:
    """Every entry of a listing the Admin API answers in pages."""
    found: list[dict[str, Any]] = []
    first = 0
    while True:
        _s, _h, page = admin.request("GET", path, query={**query, "first": str(first), "max": str(_PAGE)})
        found.extend(page or [])
        if len(page or []) < _PAGE:
            return found
        first += _PAGE


def approved_user_ids(admin: Any, realm: str) -> set[str]:
    """The ids of every account that holds the role; nobody, when the realm has no such role."""
    status, _h, _role = admin.request("GET", f"/{realm}/roles/{APPROVED_ROLE}", allow=(404,))
    if status == 404:
        return set()
    return {str(user["id"]) for user in _every(admin, f"/{realm}/roles/{APPROVED_ROLE}/users", {})}


def anybody_approved(admin: Any, realm: str) -> bool:
    """Whether at least one account holds the role: one entry is read, however many hold it."""
    status, _h, page = admin.request(
        "GET", f"/{realm}/roles/{APPROVED_ROLE}/users", query={"first": "0", "max": "1"}, allow=(404,)
    )
    return status != 404 and bool(page)


def is_service_account(user: dict[str, Any]) -> bool:
    """Whether *user* is the account Keycloak keeps for a client's service account: never an application."""
    return bool(user.get("serviceAccountClientId")) or str(user.get("username") or "").startswith(
        RESERVED_LOGIN_PREFIXES
    )


def contact_of(user: dict[str, Any]) -> str:
    """What the applicant typed as their address on the registration page; empty when the account has none."""
    values = (user.get("attributes") or {}).get(CONTACT_ATTRIBUTE) or []
    value = values[0] if isinstance(values, list) and values else ""
    return value.strip() if isinstance(value, str) else ""


def not_an_application(user: dict[str, Any]) -> str | None:
    """Why *user* cannot be an application, read off the account itself; ``None`` when it can be one.

    Two things the registration page leaves and nothing else does, both required:

    * no ``email``. The realm's profile lets only an administrator write it, so somebody who
      applies cannot have one, and every account an operator opens (``add-user``, the first
      administrator) or an administrator approved does have one;
    * the contact address. The page requires it; no operator action writes it.

    Neither can be changed by the applicant before the account is approved: changing an
    account takes signing in, which is what an application cannot do. Faking them on
    somebody else's account takes the Admin API, which can delete the account outright.

    This does not look at the role or at groups; :func:`accounts_apart` does.
    """
    if is_service_account(user):
        return "a client's service account"
    if str(user.get("email") or "").strip() or user.get("emailVerified"):
        return "it has an e-mail address, which only an administrator can give an account"
    if not contact_of(user):
        return "it has no contact address, which the application page always leaves"
    return None


def group_names_of(admin: Any, realm: str, user_id: str) -> list[str]:
    """The names of the groups the account is in."""
    _s, _h, groups = admin.request("GET", f"/{realm}/users/{user_id}/groups")
    return sorted(str(group.get("name") or "") for group in groups or [])


def shaped_like_an_application(user: dict[str, Any]) -> bool:
    """Whether :data:`APPLICATION_SHAPED` selects the account: no verified address, and a contact address."""
    return not user.get("emailVerified") and "@" in contact_of(user)


def _count(admin: Any, realm: str, query: dict[str, str]) -> int:
    _s, _h, count = admin.request("GET", f"/{realm}/users/count", query=query)
    return int(count or 0)


def application_page(
    admin: Any, realm: str, *, first: int, size: int, search: str | None
) -> tuple[list[dict[str, Any]], int]:
    """One page of the accounts :data:`APPLICATION_SHAPED` selects, by login name, and how many it selects in all.

    Two requests, however many accounts the realm holds: the realm counts and pages them
    itself. *search* keeps the login names that contain it. Shaped like an application is
    not yet one: the role, and :func:`accounts_apart`, say which of them are not.
    """
    query = {**APPLICATION_SHAPED, **({"username": search} if search else {})}
    _s, _h, page = admin.request(
        "GET",
        f"/{realm}/users",
        query={**query, "first": str(first), "max": str(size), "briefRepresentation": "false"},
    )
    return list(page or []), _count(admin, realm, query)


@dataclass(frozen=True)
class Apart:
    """The accounts without the role that are not applications (:func:`accounts_apart`).

    Attributes:
        named: ``{"id", "username", "why"}`` each, by login name.
        unnamed: How many more there are that cannot be named without reading every account.
        shaped: The accounts of *named* that :data:`APPLICATION_SHAPED` selects all the same.
    """

    named: list[dict[str, Any]]
    unnamed: int
    shaped: list[dict[str, Any]]


def accounts_apart(admin: Any, realm: str, approved: set[str]) -> Apart:
    """The accounts without the role (*approved* holds the ids of those with it) that are not applications.

    An operator has to look at each of them (``add-user`` gives an account with an address its
    role back; so does the next run of the initializer when the address is verified), and
    nothing here touches one. They are read from what only an administrator's path makes, so
    that the cost follows the number of accounts that may sign in, never the number of
    applications:

    * every account with an address, or with one marked verified: an application has neither;
    * every member of a group: an application is in none;
    * counted and not named: the accounts with neither an address nor a contact address.
      Naming them would take reading every account; the realm counts them.
    """
    named: dict[str, tuple[dict[str, Any], str]] = {}
    for query in WITH_ADDRESS:
        for user in _every(admin, f"/{realm}/users", {**query, "briefRepresentation": "false"}):
            user_id = str(user["id"])
            why = not_an_application(user)
            if user_id not in approved and user_id not in named and not is_service_account(user) and why:
                named[user_id] = (user, why)
    in_groups: dict[str, tuple[dict[str, Any], list[str]]] = {}
    _s, _h, groups = admin.request("GET", f"/{realm}/groups", query={"max": "1000"})
    for group in groups or []:
        for user in _every(admin, f"/{realm}/groups/{group['id']}/members", {"briefRepresentation": "false"}):
            entry = in_groups.setdefault(str(user["id"]), (user, []))
            entry[1].append(str(group.get("name") or ""))
    for user_id, (user, names) in in_groups.items():
        if user_id in approved or user_id in named or is_service_account(user):
            continue
        listed = ", ".join(sorted(names))
        why = not_an_application(user) or (
            f"it is in a group ({listed}), where only an operator or an approval puts an account"
        )
        named[user_id] = (user, why)
    # Neither an address nor a contact address: every account, less those with an address, less
    # those with a contact address and none (both queries hold the accounts with both).
    address, contact = {"email": "@", "exact": "false"}, {"q": f"{CONTACT_ATTRIBUTE}:@", "exact": "false"}
    neither = (
        _count(admin, realm, {})
        - _count(admin, realm, address)
        - _count(admin, realm, contact)
        + _count(admin, realm, {**address, **contact})
    )
    neither -= sum(
        1 for user, _why in named.values() if not str(user.get("email") or "").strip() and not contact_of(user)
    )
    listed_apart = sorted(
        (
            {"id": user_id, "username": str(user.get("username") or ""), "why": why}
            for user_id, (user, why) in named.items()
        ),
        key=lambda entry: entry["username"],
    )
    return Apart(
        named=listed_apart,
        unnamed=max(neither, 0),
        shaped=[user for user, _why in named.values() if shaped_like_an_application(user)],
    )


def gate_bound(admin: Any, realm: str) -> bool:
    """Whether the realm's sign-in flow is the one that refuses an account without the role.

    Until it is, the role means nothing yet: the accounts that exist have not all been given
    it, and "without the role" must not be read as anything.
    """
    _s, _h, representation = admin.request("GET", f"/{realm}")
    return str((representation or {}).get("browserFlow") or "") in BROWSER_FLOWS


def gate_was_installed(admin: Any, realm: str) -> bool:
    """Whether the realm carries a trace of the gate: the role, or one of the gate's own flows.

    Tells "the initializer never ran here" from "the gate was here and the realm is bound to
    another flow now" (or the initializer is in the middle of its first run). Only in the
    first case is there nothing to say.
    """
    status, _h, _role = admin.request("GET", f"/{realm}/roles/{APPROVED_ROLE}", allow=(404,))
    if status != 404:
        return True
    _s, _h, flows = admin.request("GET", f"/{realm}/authentication/flows")
    ours = set(BROWSER_FLOWS) | set(REGISTRATION_FLOWS)
    return any(flow.get("alias") in ours for flow in flows or [])


def gate_problem(admin: Any, realm: str) -> str | None:
    """Why the realm does not hold an unapproved account back as it must; ``None`` when it does.

    The role exists, the realm's sign-in and registration flows are ours, and each has
    exactly the steps it must have. Anything else is a realm somebody changed since the
    initializer ran: the registration page must not be open on it.
    """
    status, _h, _role = admin.request("GET", f"/{realm}/roles/{APPROVED_ROLE}", allow=(404,))
    if status == 404:
        return f"the realm has no {APPROVED_ROLE!r} role"
    _s, _h, representation = admin.request("GET", f"/{realm}")
    for what, key, names, steps in (
        ("sign-in", "browserFlow", BROWSER_FLOWS, browser_flow_steps()),
        ("registration", "registrationFlow", REGISTRATION_FLOWS, registration_flow_steps()),
    ):
        bound = str((representation or {}).get(key) or "")
        if bound not in names:
            return f"the realm's {what} flow is {bound!r}, not the one that refuses an unapproved account"
        if _flow_shape(admin, realm, bound) != _flatten(steps):
            return f"the realm's {what} flow {bound!r} does not have the steps it must have"
    return None


def approve_vouched_accounts(admin: Any, realm: str) -> list[str]:
    """Give the role to every account whose address an administrator vouched for. Returns their login names.

    On **every** run. A verified address is something only an administrator path writes
    (``add-user``, the first administrator, an approval); an account that has one and not
    the role is not somebody waiting, it is an account whose mark is missing: the gate is
    being put in place for the first time, the role was deleted and made again, or an
    approval stopped before its last step.
    An account without a verified address could not sign in before the gate either and is
    left as it is (an application, or something for the operator to look at).
    """
    approved = approved_user_ids(admin, realm)
    granted: list[str] = []
    for user in _every(admin, f"/{realm}/users", {"emailVerified": "true", "briefRepresentation": "false"}):
        if str(user["id"]) in approved or is_service_account(user):
            continue
        if not user.get("emailVerified") or not str(user.get("email") or "").strip():
            continue
        grant_approved(admin, realm, str(user["id"]))
        granted.append(str(user.get("username") or ""))
    return sorted(granted)


# ── the two flows ────────────────────────────────────────────────────────────

# A flow as a tree of steps. A step is ``(kind, name, requirement, config, children)``:
# ``kind`` "flow" (a sub-flow; *name* is the suffix of its alias) or "form" (the registration
# form, a sub-flow of its own type) or "execution" (*name* is the authenticator's id).
Step = tuple[str, str, str, dict[str, str] | None, tuple[Any, ...]]


def browser_flow_steps() -> tuple[Step, ...]:
    """The sign-in flow: recognise the person as the built-in flow does, then refuse an unapproved account.

    Recognising is the session's cookie, or the password and then a one-time code if the
    account has one. The refusal is a step of its own at the top, after both ways of being recognised: an
    account that loses the role is refused at its next authorization request although its
    session cookie is still good.
    """
    return (
        (
            "flow",
            "sign-in",
            "REQUIRED",
            None,
            (
                ("execution", "auth-cookie", "ALTERNATIVE", None, ()),
                (
                    "flow",
                    "forms",
                    "ALTERNATIVE",
                    None,
                    (
                        ("execution", "auth-username-password-form", "REQUIRED", None, ()),
                        (
                            "flow",
                            "otp",
                            "CONDITIONAL",
                            None,
                            (
                                ("execution", "conditional-user-configured", "REQUIRED", None, ()),
                                ("execution", "auth-otp-form", "REQUIRED", None, ()),
                            ),
                        ),
                    ),
                ),
            ),
        ),
        (
            "flow",
            "gate",
            "CONDITIONAL",
            None,
            (
                (
                    "execution",
                    "conditional-user-role",
                    "REQUIRED",
                    {"condUserRole": APPROVED_ROLE, "negate": "true"},
                    (),
                ),
                ("execution", "deny-access-authenticator", "REQUIRED", {"denyErrorMessage": MESSAGE_PENDING}, ()),
            ),
        ),
        # The same refusal for an account without an e-mail address, as a step that reads no
        # role: the condition above does not match when the role it names is gone (measured),
        # and then this is what still refuses an application. Every account that may sign in
        # has an address (an operator's, or the made-up one); only an administrator writes it.
        (
            "flow",
            "address",
            "CONDITIONAL",
            None,
            (
                (
                    "execution",
                    "conditional-user-attribute",
                    "REQUIRED",
                    {"attribute_name": "email", "attribute_expected_value": ".+", "regex": "true", "not": "true"},
                    (),
                ),
                ("execution", "deny-access-authenticator", "REQUIRED", {"denyErrorMessage": MESSAGE_PENDING}, ()),
            ),
        ),
    )


def registration_flow_steps() -> tuple[Step, ...]:
    """Create the account with its password, then stop: registering signs nobody in."""
    return (
        (
            "form",
            "form",
            "REQUIRED",
            None,
            (
                ("execution", "registration-user-creation", "REQUIRED", None, ()),
                (
                    "execution",
                    "registration-password-action",
                    "REQUIRED",
                    # Without it the form asks for no password while the realm requires a
                    # verified address (see the module's docstring).
                    {"always_set_password_on_register_form": "true"},
                    (),
                ),
            ),
        ),
        ("execution", "deny-access-authenticator", "REQUIRED", {"denyErrorMessage": MESSAGE_SUBMITTED}, ()),
    )


def _flatten(steps: tuple[Step, ...], level: int = 0) -> list[tuple[int, str, str, str, tuple[tuple[str, str], ...]]]:
    """The steps in the order and form the server lists a flow's executions in."""
    flat = []
    for kind, name, requirement, config, children in steps:
        flat.append(
            (level, kind if kind != "execution" else "", name, requirement, tuple(sorted((config or {}).items())))
        )
        flat.extend(_flatten(children, level + 1))
    return flat


def _flow_shape(
    admin: Any, realm: str, alias: str
) -> list[tuple[int, str, str, str, tuple[tuple[str, str], ...]]] | None:
    """The flow *alias* as the server holds it, comparable with :func:`_flatten`; ``None`` when there is none."""
    status, _h, executions = admin.request("GET", f"/{realm}/authentication/flows/{alias}/executions", allow=(404,))
    if status == 404:
        return None
    shape = []
    for execution in executions or []:
        config: dict[str, str] = {}
        if execution.get("authenticationConfig"):
            _s, _h, held = admin.request("GET", f"/{realm}/authentication/config/{execution['authenticationConfig']}")
            config = dict((held or {}).get("config") or {})
        if execution.get("authenticationFlow"):
            kind = "form" if execution.get("providerId") == "registration-page-form" else "flow"
            name = str(execution.get("displayName") or "")[len(alias) + 1 :]
        else:
            kind, name = "", str(execution.get("providerId") or "")
        shape.append(
            (
                int(execution.get("level", 0)),
                kind,
                name,
                str(execution.get("requirement")),
                tuple(sorted(config.items())),
            )
        )
    return shape


def _build_steps(admin: Any, realm: str, top: str, parent: str, steps: tuple[Step, ...]) -> None:
    base = f"/{realm}/authentication/flows"
    for kind, name, requirement, config, children in steps:
        if kind == "execution":
            admin.request("POST", f"{base}/{parent}/executions/execution", {"provider": name})
        else:
            admin.request(
                "POST",
                f"{base}/{parent}/executions/flow",
                {
                    "alias": f"{top}-{name}",
                    "type": "form-flow" if kind == "form" else "basic-flow",
                    # Only read for a form flow: the page that renders it.
                    "provider": "registration-page-form",
                    "description": "",
                },
            )
        # The step just added is the last one of its parent; the listing of the top flow
        # shows every level, so it is found by what it is and where it hangs.
        _s, _h, executions = admin.request("GET", f"{base}/{parent}/executions")
        wanted = f"{top}-{name}" if kind != "execution" else name
        added = [
            execution
            for execution in executions or []
            if int(execution.get("level", 0)) == 0
            and (execution.get("displayName") if kind != "execution" else execution.get("providerId")) == wanted
        ][-1]
        if added.get("requirement") != requirement:
            admin.request("PUT", f"{base}/{parent}/executions", {**added, "requirement": requirement})
        if config:
            admin.request(
                "POST",
                f"/{realm}/authentication/executions/{added['id']}/config",
                {"alias": f"{top}-{name}-{added['id'][:8]}", "config": config},
            )
        if children:
            _build_steps(admin, realm, top, f"{top}-{name}", children)


def _delete_flow(admin: Any, realm: str, alias: str) -> None:
    _s, _h, flows = admin.request("GET", f"/{realm}/authentication/flows")
    for flow in flows or []:
        if flow.get("alias") == alias:
            admin.request("DELETE", f"/{realm}/authentication/flows/{flow['id']}")


def ensure_flow(admin: Any, realm: str, names: tuple[str, str], steps: tuple[Step, ...], bound: str) -> str:
    """Make sure one of *names* is a flow of exactly *steps*; returns its alias (not yet bound by this call).

    *bound* is the flow the realm uses now. When that is one of ours and has the right shape
    nothing is done. Otherwise the other name is built from nothing (a leftover of an earlier,
    interrupted run is deleted first): the caller binds it, and the one that was bound can
    then be deleted with :func:`drop_stale_flow`.
    """
    wanted = _flatten(steps)
    if bound in names and _flow_shape(admin, realm, bound) == wanted:
        return bound
    alias = names[1] if bound == names[0] else names[0]
    _delete_flow(admin, realm, alias)
    admin.request(
        "POST",
        f"/{realm}/authentication/flows",
        {"alias": alias, "providerId": "basic-flow", "topLevel": True, "builtIn": False, "description": ""},
    )
    _build_steps(admin, realm, alias, alias, steps)
    built = _flow_shape(admin, realm, alias)
    if built != wanted:
        raise RuntimeError(f"the flow {alias!r} is not what was asked for after building it: {built!r}")
    return alias


def drop_stale_flow(admin: Any, realm: str, names: tuple[str, str], bound: str) -> None:
    """Delete the one of *names* that is not bound any more."""
    for alias in names:
        if alias != bound:
            _delete_flow(admin, realm, alias)


def ensure_messages(admin: Any, realm: str, frame: dict[str, dict[str, str]] | None = None) -> None:
    """Write the texts of the form, the two notices and the page's frame, in both languages.

    *frame* is the tab's title and the header per language (idp_init.PAGE_FRAME).
    """
    for locale, own in MESSAGES.items():
        texts = {**own, **(frame or {}).get(locale, {})}
        _s, _h, held = admin.request("GET", f"/{realm}/localization/{locale}")
        if any((held or {}).get(key) != text for key, text in texts.items()):
            admin.request("POST", f"/{realm}/localization/{locale}", texts)


def disable_profile_verification(admin: Any, realm: str) -> None:
    """Switch the "complete your profile" step off.

    The contact address is required of somebody who applies. With that step on, every
    account an operator opened (which has none) would be stopped at its next sign-in and
    asked for one.
    """
    _s, _h, actions = admin.request("GET", f"/{realm}/authentication/required-actions")
    for action in actions or []:
        if action.get("alias") == "VERIFY_PROFILE" and (action.get("enabled") or action.get("defaultAction")):
            admin.request(
                "PUT",
                f"/{realm}/authentication/required-actions/VERIFY_PROFILE",
                {**action, "enabled": False, "defaultAction": False},
            )


def install_gate(admin: Any, realm: str, frame: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    """Put the role, the texts and the two flows in place and bind the flows. Safe to run repeatedly.

    Order matters. The accounts that exist are given the role **before** the sign-in flow that
    asks for it is bound; the caller opens the registration form after this has returned,
    never before. Between the role being created and the accounts being given it, an account
    "without the role" is every account: nothing may read that as "an application" (the
    applications function does nothing until the flow is bound, and never takes an account
    with an address for an application).

    ``accountsApproved`` counts the accounts given the role on this run and
    ``accountsRepaired`` names them when the gate was already in place: that is not a
    migration but a mark that had gone missing, and the operator should know why.
    """
    ensure_approved_role(admin, realm)
    ensure_messages(admin, realm, frame)
    disable_profile_verification(admin, realm)
    _s, _h, representation = admin.request("GET", f"/{realm}")
    bound_browser = str((representation or {}).get("browserFlow") or "")
    bound_registration = str((representation or {}).get("registrationFlow") or "")
    first_time = bound_browser not in BROWSER_FLOWS
    vouched = approve_vouched_accounts(admin, realm)
    browser = ensure_flow(admin, realm, BROWSER_FLOWS, browser_flow_steps(), bound_browser)
    registration = ensure_flow(admin, realm, REGISTRATION_FLOWS, registration_flow_steps(), bound_registration)
    if (browser, registration) != (bound_browser, bound_registration):
        admin.request("PUT", f"/{realm}", {"browserFlow": browser, "registrationFlow": registration})
    drop_stale_flow(admin, realm, BROWSER_FLOWS, browser)
    drop_stale_flow(admin, realm, REGISTRATION_FLOWS, registration)
    return {
        "browserFlow": browser,
        "registrationFlow": registration,
        "gateInstalled": first_time,
        "accountsApproved": len(vouched),
        "accountsRepaired": [] if first_time else vouched,
    }


# ── whether the form is open ─────────────────────────────────────────────────


def _realm_attributes(admin: Any, realm: str) -> tuple[dict[str, Any], dict[str, str]]:
    _s, _h, representation = admin.request("GET", f"/{realm}")
    return dict(representation or {}), dict((representation or {}).get("attributes") or {})


def set_realm_attributes(admin: Any, realm: str, changes: dict[str, str]) -> None:
    """Set realm attributes of this module, keeping every other one (a realm update replaces the map)."""
    _representation, attributes = _realm_attributes(admin, realm)
    merged = {**attributes, **changes}
    if merged != attributes:
        admin.request("PUT", f"/{realm}", {"attributes": merged})


def apply_registration_switch(admin: Any, realm: str) -> dict[str, Any]:
    """Open or close the registration form according to the rule, and say which and why.

    Open only when the gate is intact (:func:`gate_problem`), the deployment has a console
    to decide applications in, and no operator closed it. How many applications wait is not
    part of the rule. ``problem`` says what is wrong with the gate when that is the reason.
    """
    representation, attributes = _realm_attributes(admin, realm)
    problem = gate_problem(admin, realm)
    if problem:
        reason = "gate changed"
    elif attributes.get(ATTRIBUTE_ENABLED) != "true":
        reason = "no console"
    elif attributes.get(ATTRIBUTE_CLOSED) == "true":
        reason = "closed by an operator"
    else:
        reason = ""
    is_open = not reason
    if bool(representation.get("registrationAllowed")) != is_open:
        admin.request("PUT", f"/{realm}", {"registrationAllowed": is_open})
    answer = {"open": is_open, "reason": reason or None}
    return {**answer, "problem": problem} if problem else answer


def has_signed_in(admin: Any, realm: str, user_id: str) -> bool:
    """Whether the realm knows of the account ever having finished signing in.

    A session it holds now, or a LOGIN event it still keeps (a month). An application has
    neither: the sign-in flow refuses it before either exists.
    """
    _s, _h, sessions = admin.request("GET", f"/{realm}/users/{user_id}/sessions")
    if sessions:
        return True
    _s, _h, events = admin.request("GET", f"/{realm}/events", query={"type": "LOGIN", "user": user_id, "max": "1"})
    return bool(events)


def registration_source(admin: Any, realm: str, user_id: str) -> str | None:
    """The address the entry saw when the account was registered; ``None`` when the realm no longer knows.

    Read from the realm's own REGISTER event of the account (kept for a month). An account
    without one - older than that, or not created by the form - has no source.
    """
    _s, _h, events = admin.request("GET", f"/{realm}/events", query={"type": "REGISTER", "user": user_id, "max": "1"})
    address = str((events or [{}])[0].get("ipAddress") or "")
    return address or None
