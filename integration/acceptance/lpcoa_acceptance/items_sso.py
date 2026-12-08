"""统一登录剩下的五项：32 到 36。

每一项自己开户、自己登录，可以单独重跑。走的是协议（身份源的登录页直接提交表单），页面的渲染不在这里。

数据页面这一半（coa/docs/cn/interfaces/entry.md 第 14.7 节）：浏览器里没有任何 COA 的令牌，数据请求只带控制台的会话，
所以"另一边的会话"说的就是同一个会话：控制台的会话一结束，数据请求立刻 401。
"""

from __future__ import annotations

import base64
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from . import idp
from .console import APPLY_PATH, LOGIN_CLIENT, OIDC_CALLBACK_PATH, SESSION_COOKIE, SIGN_IN_FIRST, ConsoleError
from .http import Cookie, HttpError, origin_of
from .items import ADMIN_USER_VARIABLE, CONCURRENT, EXPIRY, IDP_SURFACE, OWN_GRANTS_PATH, SIGN_OUT, TOKEN_MIXING, Context, answers, new_password, outcome

EXPIRED = "auth.account_expired"


def _follow_sign_out(ctx: Context, session: Any, url: str) -> list[str]:
    """跟着登出地址走到回到控制台为止；返回经过的地址（不带查询串）。中途出现页面（要人点确认）就停在那里。"""
    hops = []
    answer = session.agent.get(url)
    for _ in range(6):
        hops.append(f"{answer.status} {answer.url.split('?')[0]}")
        target = answer.location
        if answer.status not in (301, 302, 303, 307) or not target:
            break
        if target.startswith(ctx.console_url):
            hops.append(f"-> {target.split('?')[0]}")
            break
        answer = session.agent.get(target)
    return hops


def _refused(response: Any) -> bool:
    return (response.status, response.code) == (401, SIGN_IN_FIRST)


# ---- 32 登出后另一边的会话 -----------------------------------------------------------------


def sign_out(ctx: Context) -> None:
    with ctx.item(SIGN_OUT) as it:
        session, account, _row = ctx.ready_member("out")
        if ctx.data_pages(it):
            it.require("before.data_pages_answer", answers(ctx.own_grants(session)))

        # 在控制台登出：控制台自己结束会话，数据请求跟着立刻被拒；身份源的会话也结束
        before = session.session_cookie()
        answer = session.logout()
        target = str(answer.get("logout_url") or "")
        # 还没去身份源之前就看：登出之前的那个 Cookie 再放回去也不认，是控制台自己结束了会话，不是等身份源来通知
        replay = ctx.new_console()
        if before is not None:
            replay.agent.put_cookie(ctx.console_url, before)
        it.check("console_sign_out.console_session_ended", before is not None and replay.status_of("/api/agents") == 401 and session.status_of("/api/agents") == 401)
        if ctx.data_pages(it):
            with_the_old_cookie = ctx.own_grants(replay)
            it.check("console_sign_out.data_pages_refused_at_once", before is not None and _refused(with_the_old_cookie) and _refused(ctx.own_grants(session)),
                     outcome(with_the_old_cookie))
        it.require("console_sign_out.names_the_providers_end_session", target.startswith(ctx.issuer + "/"), {"logout_url": target.split("?")[0]})
        hops = _follow_sign_out(ctx, session, target)
        it.check("console_sign_out.returns_to_the_console_without_a_confirmation_page", hops[-1].startswith(f"-> {ctx.console_url}"), hops)

        # 身份源的会话也结束了：再登录要重新输密码
        again = session.sso_sign_in(account, ctx.issuer)
        it.require("second_sign_in.reaches_the_console", again.kind == "console", again.brief())
        it.check("second_sign_in.asks_for_the_password_again", again.form_shown, again.brief())
        if ctx.data_pages(it):
            it.require("second_sign_in.data_pages_answer_again", answers(ctx.own_grants(session)))

        # 反过来：这个人在身份源那一侧登出（身份源自己的登出地址，页面上点确认），控制台的会话在时限内失效，数据请求跟着被拒
        document = idp.discovery(session.agent, ctx.issuer)
        ended = idp.sign_out_at_the_provider(session.agent, str(document.get("end_session_endpoint")))
        it.require("provider_sign_out.accepted", ended, "the provider's own sign-out page was confirmed" if ended else "no confirmation form at the provider's sign-out address")
        took = ctx.poll(lambda: session.status_of("/api/agents") == 401, ctx.args.logout_wait_seconds, 2)
        it.check("provider_sign_out.ends_the_console_session", took is not None,
                 f"within {ctx.args.logout_wait_seconds} s" if took is None else f"{took} s")
        if ctx.data_pages(it):
            after = ctx.own_grants(session)
            it.check("provider_sign_out.data_pages_refused", after.status == 401, outcome(after))
        it.highlight("seconds until the console session ended after the provider's sign-out", took)


# ---- 33 到期账号 ---------------------------------------------------------------------------


def expiry(ctx: Context) -> None:
    with ctx.item(EXPIRY) as it:
        session, account, row = ctx.ready_member("exp")
        it.require("before.session_works", session.status_of("/api/agents") == 200)
        if ctx.data_pages(it):
            before = ctx.own_grants(session)
            it.require("before.data_pages_answer", answers(before), outcome(before))

        admin = ctx.admin()
        admin.patch_user(row["id"], {"expires_at": "2020-01-01T00:00:00Z"})
        try:
            it.check("expired.session_refused_at_once", session.status_of("/api/agents") == 401)
            # 数据页面：每个请求都重新核对账号，不等令牌自己过期
            if ctx.data_pages(it):
                at_once = ctx.own_grants(session)
                it.check("expired.data_pages_refused_at_once", _refused(at_once), outcome(at_once))
            fresh = ctx.new_console()
            again = fresh.sso_sign_in(account, ctx.issuer)
            # 控制台说"已到期"；到期已经同步到身份源的话，是身份源先拒绝
            it.check("expired.a_new_sign_in_is_refused", (again.kind, again.code) == ("refused", EXPIRED) or again.kind == "idp-refused", again.brief())
            # 身份源那边的会话可能还在（控制台里的到期它不知道）：重新登录这一趟之后，数据请求仍然拿不到
            if ctx.data_pages(it):
                after_trying = ctx.own_grants(fresh)
                it.check("expired.signing_in_again_does_not_reach_the_data_pages", _refused(after_trying) and _refused(ctx.own_grants(session)), outcome(after_trying))
            listed = ctx.admin().find_user(account.login) or {}
            it.check("expired.console_shows_it", listed.get("state") == "expired" or listed.get("days_remaining") == 0,
                     {key: listed.get(key) for key in ("status", "state", "days_remaining")})
        finally:
            admin.patch_user(row["id"], {"extend_days": 7})
        restored = session.sso_sign_in(account, ctx.issuer)
        it.check("extended.signs_in_again", restored.kind == "console", restored.brief())
        if ctx.data_pages(it):
            it.check("extended.data_pages_answer_again", answers(ctx.own_grants(session)))


# ---- 34 一个产品的凭据打不开另一个 ---------------------------------------------------------


def token_mixing(ctx: Context) -> None:
    """浏览器里现在只有一样凭据：控制台的会话 Cookie；另一样是程序手里的、成员本人的 `/v1` 访问凭证。

    控制台的会话打开数据页面的转发接口是**对的**（它就是数据页面的凭据）；要拒绝的是：访问凭证当会话或当数据页面的令牌用、
    会话 Cookie 的值当访问凭证或当令牌用、绕过控制台直接拿它们去找 COA 的入口。
    """
    with ctx.item(TOKEN_MIXING) as it:
        session, account, _row = ctx.ready_member("mix")
        base = ctx.data_base()
        credential = ctx.paired(it, session, account, f"{ctx.key_name}-mix")
        cookie = session.session_cookie()
        it.require("setup.session_cookie", cookie is not None)
        assert cookie is not None
        ctx.masker.add(cookie.value)
        it.require("controls.the_session_and_the_credential_open_what_they_are_for", (session.status_of("/api/agents"), session.v1_status(credential)) == (200, 200))
        ready = ctx.data_pages(it)  # 数据请求还没接通时，下面"打不开数据请求"的几条什么也说明不了，不做
        if ready:
            it.require("controls.the_session_opens_the_data_pages", answers(ctx.own_grants(session)))

        def data(headers: dict[str, str]) -> int:  # 不带会话的访客，带着别的东西来要数据
            return ctx.new_console().data_api(base, OWN_GRANTS_PATH, headers=headers).status

        forged = ctx.new_console()
        forged.agent.put_cookie(ctx.console_url, Cookie(SESSION_COOKIE, credential, "/api"))
        if ready:
            tried = {"as a bearer token": data({"Authorization": f"Bearer {credential}"}), "as the session cookie": ctx.own_grants(forged).status}
            it.check("v1_credential.does_not_open_the_data_pages", set(tried.values()) == {401}, tried)
        on_the_console = {"as the session cookie": forged.status_of("/api/agents"),
                          "as a bearer token": ctx.new_console().call("GET", "/api/agents", headers={"Authorization": f"Bearer {credential}"}).status}
        it.check("v1_credential.is_not_a_console_session", set(on_the_console.values()) == {401}, on_the_console)
        if ready:
            as_bearer = data({"Authorization": f"Bearer {cookie.value}"})
            it.check("console_session.only_counts_as_the_cookie", as_bearer == 401, {"the cookie's value as a bearer token, without the cookie": as_bearer})
        as_credential = session.v1_status(cookie.value)
        it.check("console_session.is_not_a_v1_credential", as_credential == 401, {"status": as_credential})

        # 绕过控制台直接找 COA 的入口：入口只认控制台后端替用户取的令牌，而且只认从控制台主机来的连接
        entry = origin_of(ctx.issuer) + "/api" + OWN_GRANTS_PATH
        direct = {
            "no credential": session.agent.request("GET", entry, headers={"Accept": "application/json"}, cookies=False).status,
            "the console's session cookie": session.agent.request(
                "GET", entry, headers={"Accept": "application/json", "Cookie": f"{SESSION_COOKIE}={cookie.value}"}, cookies=False).status,
            "the session cookie's value as a bearer token": session.agent.request(
                "GET", entry, headers={"Accept": "application/json", "Authorization": f"Bearer {cookie.value}"}, cookies=False).status,
            "the /v1 access credential as a bearer token": session.agent.request(
                "GET", entry, headers={"Accept": "application/json", "Authorization": f"Bearer {credential}"}, cookies=False).status,
        }
        it.check("entry.opens_to_none_of_the_consoles_credentials", set(direct.values()) <= {401, 403}, direct)
        it.observe("revoke the access credential", session.revoke_all_credentials())
        it.highlight("not covered here", "a token of the identity provider at the console: the browser holds none, so there is nothing to try with")


# ---- 35 身份源的暴露面：管理台、自己注册进不来、输错锁定 -----------------------------------
#
# 这一项要防的是"任何人自己注册就能进"。身份源收不收申请由运维的开关定（``set-applications``），两种状态各有各的证明：
#
# * 申请页关着：登录页上没有申请入口，申请地址不给表单。
# * 申请页开着：登录页有"申请账户"；申请出来的账号在管理员批准之前什么都拿不到——登录被拒，哪个客户端都不给授权码
#   和令牌，控制台和入口都不认；管理员在控制台批准之后才登得进来；被拒绝的申请随即删掉；定时做的那一次检查不删任何
#   账号——等着的申请不限条数、不因为等得久被删。规则见 coa/docs/cn/interfaces/idp.md §8a 和 launchpad/docs/cn/interfaces/users-and-ownership.md
#   里申请的那几条接口。
#
# 开关的状态取身份源自己在发现文档里说的（``prompt=create``），不取页面上有没有链接：页面是被判定的那一方。

#: 申请人的登录名要过入口和身份源的同一条规则（coa/entry/src/coa_entry/bundled_idp.py 的 LOGIN_NAME 和
#: RESERVED_LOGIN_FRAGMENTS）：这一轮的标识加上去之后不能超长，运行号里也不能带这几个字样
APPLICANT_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}")
RESERVED_FRAGMENTS = ("admin", "root", "support", "security", "sysop", "helpdesk", "official", "launchpad")


def applicant_name_fits(name: str) -> bool:
    return bool(APPLICANT_NAME.fullmatch(name)) and not any(fragment in name for fragment in RESERVED_FRAGMENTS)


def idp_surface(ctx: Context) -> None:
    entry = origin_of(ctx.issuer)
    with ctx.item(IDP_SURFACE) as it:
        visitor = ctx.new_console()
        closed = {path: visitor.agent.get(entry + path, cookies=False).status
                  for path in ("/idp/admin/", "/idp/admin/master/console/", "/idp/realms/master/.well-known/openid-configuration")}
        it.check("admin_console_and_master_realm.not_served", set(closed.values()) == {404}, closed)

        target, _facts = visitor.sso_begin("/")
        page = visitor.agent.get(target)
        text = page.text.lower()
        it.require("sign_in_page.shown", page.status == 200 and any("password" in form.fields for form in idp.read_page(page.text).forms), {"status": page.status})
        it.check("password_reset.no_link_on_the_sign_in_page", "login-actions/reset-credentials" not in text)
        discovery = idp.discovery(visitor.agent, ctx.issuer)
        taking = idp.offers_applications(discovery)
        it.highlight("account applications at the identity provider", "open: judged by what an applicant can and cannot do" if taking
                     else "closed: judged by the absence of the entry and of the form")
        link = idp.application_link(page.text)

        # 这一轮由运维开的一个账号：先开好。申请页开着时，它还是"清理不碰真账号"的见证（开了、从没登录过）
        account = ctx.open_account("lock")
        if taking:
            _applications(ctx, it, visitor, link, discovery, account)
        else:
            it.check("self_registration.no_link_on_the_sign_in_page", link is None and "kc-registration" not in text)
            _verifier, challenge = idp.pkce_pair()
            query = urllib.parse.urlencode({"client_id": LOGIN_CLIENT, "response_type": "code", "scope": "openid", "state": "x",
                                            "redirect_uri": ctx.console_url + OIDC_CALLBACK_PATH, "code_challenge": challenge, "code_challenge_method": "S256"})
            direct = visitor.agent.get(f"{ctx.issuer}/protocol/openid-connect/registrations?{query}", cookies=False)
            offered = [sorted(form.fields) for form in idp.read_page(direct.text).forms if {"email", "password-confirm"} & set(form.fields)]
            it.check("self_registration.the_registration_address_offers_no_form", not offered, {"status": direct.status, "forms": offered})
            it.observe("the console's sign-in page offers to apply (it follows what the provider last told it)", visitor.auth_status().get("apply_url"))

        # 输错锁定：这个账号连续输错之后，对的密码也登不上
        wanted = ctx.args.lockout_failures
        refused = 0
        for _ in range(wanted):
            try:
                attempt = ctx.new_console().sso_sign_in(idp.Account(account.login, new_password()), ctx.issuer)
                refused += attempt.kind == "idp-refused"
            except idp.NewPasswordRequired:  # 错的密码被接受了，身份源接着要新密码：没有被拒
                pass
        it.check("lockout.wrong_passwords_refused", refused == wanted, {"submitted": wanted, "refused": refused})
        try:
            right = ctx.new_console().sso_sign_in(idp.Account(account.login, account.password), ctx.issuer)
            locked, said = right.kind == "idp-refused", right.brief()
        except idp.NewPasswordRequired:
            locked, said = False, "the right password was accepted (the provider went on to ask for a new one)"
        it.check("lockout.the_right_password_is_refused_afterwards", locked, said)
        it.highlight("wrong passwords before the lock", wanted)


# 一个账号凭登录名和密码能拿到什么：``_held`` 到每一处问一遍，一格一个答复；``held_nothing`` 判这一行是不是处处被拒。

_CONSOLE_SIGN_IN = "the console's unified sign-in"
_CONSOLE_AFTERWARDS = "the console, asked by that browser afterwards"
_CONSOLE_LOCAL = "the console's local sign-in form"
_ENTRY = "COA's entry, given the login name and password"
ISSUED, NO_CODE = "ISSUED", "refused"
#: 身份源“登录过快”的暂时锁定有多久（Keycloak 的默认值 minimumQuickLoginWaitSeconds；身份源的初始化不改它）。
QUICK_LOGIN_LOCK_SECONDS = 60


def _code_for(ctx: Context, account: idp.Account, discovery: dict[str, Any], client: str, redirect: str) -> str:
    """这个账号在 ``client`` 上登录：身份源发不发授权码（发了的不去换令牌）。"""
    _verifier, challenge = idp.pkce_pair()
    url = idp.authorization_url(str(discovery["authorization_endpoint"]), client, redirect, "x", challenge)
    try:
        walked = idp.walk(ctx.new_console().agent, url, idp.Account(account.login, account.password), redirect, issuer=ctx.issuer)
    except idp.Refused:
        return NO_CODE
    except idp.IdpError as error:  # 没走到"发"或"拒"：既不算拿到也不算被拒，原样写出来
        return f"stopped: {type(error).__name__}"
    return ISSUED if "code=" in walked.location else "came back without a code"


def _held(ctx: Context, account: idp.Account, discovery: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    browser = ctx.new_console()
    try:
        out[_CONSOLE_SIGN_IN] = browser.sso_sign_in(idp.Account(account.login, account.password), ctx.issuer).kind
    except (idp.IdpError, ConsoleError) as error:
        out[_CONSOLE_SIGN_IN] = f"stopped: {type(error).__name__}"
    out[_CONSOLE_AFTERWARDS] = browser.status_of("/api/agents")
    out[_CONSOLE_LOCAL] = ctx.new_console().login_local(account.login, account.password).status
    for client, redirect in idp.code_clients(ctx.issuer):
        out[f"an authorization code for {client}"] = _code_for(ctx, account, discovery, client, redirect)
    for client in idp.TOKEN_CLIENTS:
        answer = idp.password_grant(ctx.new_console().agent, str(discovery["token_endpoint"]), client, account.login, account.password)
        document = answer.json()
        issued = answer.status == 200 or (isinstance(document, dict) and any(key in document for key in ("access_token", "id_token", "refresh_token")))
        out[f"a token for {client} by the password grant"] = ISSUED if issued else answer.status
    basic = base64.b64encode(f"{account.login}:{account.password}".encode()).decode()
    out[_ENTRY] = ctx.new_console().agent.request(
        "GET", origin_of(ctx.issuer) + "/api" + OWN_GRANTS_PATH, headers={"Accept": "application/json", "Authorization": f"Basic {basic}"}, cookies=False).status
    return out


def held_nothing(got: dict[str, Any]) -> bool:
    """``_held`` 的一行是不是"哪里都没拿到东西"：每一处都是明确的拒绝；没问到、出错、没有这一格都不算。"""
    codes = [value for key, value in got.items() if key.startswith("an authorization code for ")]
    tokens = [value for key, value in got.items() if key.startswith("a token for ")]
    return (got[_CONSOLE_SIGN_IN] == "idp-refused" and got[_CONSOLE_AFTERWARDS] == 401 and got[_CONSOLE_LOCAL] == 401
            and bool(codes) and all(value == NO_CODE for value in codes)
            and bool(tokens) and all(isinstance(value, int) and 400 <= value < 500 for value in tokens)
            and got[_ENTRY] in (401, 403))


def _waiting(admin: Any) -> set[str] | None:
    """管理员的申请列表里现在等着的每一条申请的编号（一页一页读完）；有一页读不出来是 ``None``。"""
    found: set[str] = set()
    while True:
        listed = admin.applications(offset=len(found))
        document = listed.json() if listed.status == 200 else None
        rows = document.get("items") if isinstance(document, dict) else None
        total = document.get("total") if isinstance(document, dict) else None
        if not isinstance(rows, list) or not isinstance(total, int):
            return None
        page = {str(row.get("id")) for row in rows if isinstance(row, dict)}
        if not page - found or len(found | page) >= total:
            return found | page
        found |= page


def _applications(ctx: Context, it: Any, visitor: Any, link: str | None, discovery: dict[str, Any], operators: idp.Account) -> None:
    """申请页开着时的那一半。``operators`` 是这一轮由运维开的一个账号（还没有登录过）。"""
    it.check("applications.entry_on_the_providers_sign_in_page", link is not None)
    offered = visitor.auth_status().get("apply_url")
    begin = visitor.apply_begin()
    asked = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(begin.location or "").query))
    it.require("applications.entry_on_the_consoles_sign_in_page",
               offered == APPLY_PATH and begin.status == 302 and (begin.location or "").startswith(ctx.issuer + "/") and asked.get("prompt") == "create",
               {"apply_url": offered, "status": begin.status, "code": begin.code, "prompt": asked.get("prompt")})
    admin = ctx.admin()
    listed = admin.applications()
    document = listed.json() if listed.status == 200 else None
    switch = document.get("registration") if isinstance(document, dict) else None
    it.require("applications.an_administrator_decides_them_in_the_console", isinstance(switch, dict) and switch.get("open") is True,
               {"status": listed.status, "code": listed.code, "registration": switch})
    first, second = ctx.applicant("ap1"), ctx.applicant("ap2")
    it.require("applicants.login_names_fit_the_providers_rule", applicant_name_fits(first) and applicant_name_fits(second),
               {"names": [first, second], "rule": "lower-case letters, digits, '.', '_', '-', 3 to 32 characters, and none of "
                + ", ".join(RESERVED_FRAGMENTS) + ": use a run id of at most 18 characters without them"})
    callback = ctx.console_url + OIDC_CALLBACK_PATH

    def submit(login: str, *, from_the_console: bool) -> tuple[idp.Account, idp.Applied]:
        applicant = idp.Account(login, new_password())
        ctx.masker.add(applicant.password)
        ctx.remember("applicants", login)  # 先记下再申请：做到一半出错，清理时也找得到它
        browser = ctx.new_console()
        if from_the_console:  # 控制台登录页上的"申请账户"
            opened = browser.apply_begin().location or ""
        else:  # 身份源登录页上的链接
            sign_in, _ = browser.sso_begin("/")
            there = idp.application_link(browser.agent.get(sign_in).text)
            opened = urllib.parse.urljoin(sign_in, there) if there else ""
        if not opened:
            return applicant, idp.Applied(said="this way to the application page was not offered")
        return applicant, idp.apply(browser.agent, opened, login=login, password=applicant.password, contact=f"{login}@example.com",
                                    callback=callback, issuer=ctx.issuer)

    # 第一条申请：从控制台登录页的"申请账户"进去。它一直等到最后才被批准
    applicant, applied = submit(first, from_the_console=True)
    it.require("application.the_form_takes_it", applied.submitted and not applied.form_again and idp.CONTACT_FIELD in applied.form_fields, applied.brief())
    it.check("application.does_not_sign_the_applicant_in", not applied.reached_the_application, applied.brief())
    waiting = admin.application_of(first)
    it.require("application.waits_in_the_administrators_list", waiting is not None and bool(waiting.get("id")), {"listed": waiting is not None})
    assert waiting is not None
    at_provider = ctx.directory.get_account(first)
    it.check("application.is_an_account_without_an_address_or_a_group",
             at_provider.get("exists") is True and not at_provider.get("email") and not at_provider.get("groups"),
             {"exists": at_provider.get("exists"), "has an address": bool(at_provider.get("email")), "groups": at_provider.get("groups")})
    held = _held(ctx, applicant, discovery)
    it.check("applicant.holds_nothing_until_approved", held_nothing(held), held)

    # 第二条申请：从身份源登录页上的链接进去；管理员拒绝，申请随即删掉
    unwanted, second_applied = submit(second, from_the_console=False)
    it.require("second_application.the_form_takes_it", second_applied.submitted and not second_applied.form_again and not second_applied.reached_the_application,
               second_applied.brief())
    row = admin.application_of(second)
    it.require("second_application.waits_in_the_administrators_list", row is not None and bool(row.get("id")), {"listed": row is not None})
    assert row is not None
    rejected = admin.reject_application(str(row["id"]))
    answer = rejected.json()
    gone = ctx.directory.get_account(second)
    it.check("rejected_application.is_deleted",
             rejected.status == 200 and isinstance(answer, dict) and answer.get("rejected") is True and gone.get("exists") is False
             and admin.application_of(second) is None,
             {"status": rejected.status, "code": rejected.code, "rejected": answer.get("rejected") if isinstance(answer, dict) else None,
              "still at the provider": gone.get("exists")})
    after = _held(ctx, unwanted, discovery)
    it.check("rejected_applicant.holds_nothing", held_nothing(after), after)

    # 定时做的那一次检查（每 15 分钟一次）：只按规矩开合申请页。等着的申请——这一轮的和别人早先提交的——一条不少，
    # 能登录的账号一个不碰；申请页开着，这个环境的登录流程是装好的那个
    waited = _waiting(admin)
    checked = ctx.directory.check_applications()
    still = _waiting(admin)
    survivors = {"the application that still waits": admin.application_of(first) is not None,
                 "every application that waited before it, other people's included": waited is not None and still is not None and waited <= still,
                 "the account an operator opened, never signed in to": ctx.directory.get_user(operators.login).get("exists") is True}
    first_admin = (ctx.deps.environ.get(ADMIN_USER_VARIABLE) or "").strip()
    if first_admin:
        survivors["the first administrator"] = ctx.directory.get_account(first_admin).get("exists") is True
    state = checked.get("registration")
    it.check("scheduled_check.deletes_no_account",
             set(checked) == {"unclassified", "registration"} and isinstance(state, dict) and state.get("open") is True and all(survivors.values()),
             {**survivors, "applications that waited before it": None if waited is None else len(waited),
              "of them gone after it": None if waited is None or still is None else len(waited - still), "the check's answer": checked})

    # 管理员批准之后才登得进来；同样的请求这时拿得到东西，说明上面的"拿不到"量的是批准，不是量法
    approved = admin.approve_application(str(waiting["id"]), ctx.args.console_workspace)
    it.require("approval.done_by_an_administrator_in_the_console", approved.status == 200, {"status": approved.status, "code": approved.code})
    # 上面 _held 对这个还没批准的申请人连着试了几种登录，都被拒。身份源把一秒之内的两次失败记成“登录过快”，把账户暂时锁
    # QUICK_LOGIN_LOCK_SECONDS 秒（Keycloak 的 minimumQuickLoginWaitSeconds，部署没有改它）。批准不写 enabled
    # （停用的账户只有 enable-user 能启用），失败记录也就不会被清掉，这把锁要等它自己过去。等过去再登：
    # 下面量的是“批准之后登得进来”，不是这把锁。
    ctx.deps.sleep(QUICK_LOGIN_LOCK_SECONDS + 5)
    signed = ctx.new_console().sso_sign_in(idp.Account(applicant.login, applicant.password), ctx.issuer)
    codes = {client: _code_for(ctx, applicant, discovery, client, redirect) for client, redirect in idp.code_clients(ctx.issuer)}
    it.check("approved_applicant.signs_in_with_the_password_they_chose", signed.kind == "console" and set(codes.values()) == {ISSUED},
             {"the console's unified sign-in": signed.brief(), "authorization codes": codes})
    member = admin.find_user(ctx.placeholder_email(first))
    it.check("approved_applicant.is_an_ordinary_member_of_the_console", member is not None and member.get("role") == "member" and member.get("status") == "active",
             None if member is None else {"role": member.get("role"), "status": member.get("status")})
    it.check("approved_application.no_longer_waits", admin.application_of(first) is None)
    it.highlight("not covered here", "an application that has waited for weeks: this run's are minutes old. The scheduled check ran once and no "
                 "application that waited before it was gone afterwards; that none is deleted for its age is unit-tested (coa/idp/tests)")


# ---- 36 多人同时登录 -----------------------------------------------------------------------


def concurrent_sign_ins(ctx: Context) -> None:
    count = ctx.args.concurrent_sign_ins
    with ctx.item(CONCURRENT) as it:
        accounts = [ctx.open_account(f"c{index:02d}") for index in range(count)]

        def one(account: idp.Account) -> tuple[str, float]:
            began = ctx.deps.monotonic()
            try:
                result = ctx.new_console().sso_sign_in(account, ctx.issuer)
                outcome = result.kind if result.kind in ("pending", "console") else f"{result.kind}: {result.code}"
            except (ConsoleError, idp.IdpError, HttpError) as error:
                outcome = f"error: {error}"
            return outcome, round(ctx.deps.monotonic() - began, 1)

        began = ctx.deps.monotonic()
        with ThreadPoolExecutor(max_workers=count) as pool:
            results = list(pool.map(one, accounts))
        elapsed = round(ctx.deps.monotonic() - began, 1)
        failed = {account.login: outcome for account, (outcome, _) in zip(accounts, results, strict=True) if outcome not in ("pending", "console")}
        it.check("everyone_signed_in", not failed, {"accounts": count, "not signed in": failed})
        it.check("nobody_throttled", not [outcome for outcome in failed.values() if "429" in outcome or "rate" in outcome.lower()], sorted(set(failed.values())))
        it.check("within_five_minutes", elapsed <= 300, {"seconds": elapsed})
        it.highlight("accounts", count)
        it.highlight("seconds for all of them", elapsed)
        it.highlight("slowest single sign-in (s)", max((seconds for _, seconds in results), default=None))
        it.highlight("not covered here", "the entry's limit counts per source address: this judges the address the run is made from")
