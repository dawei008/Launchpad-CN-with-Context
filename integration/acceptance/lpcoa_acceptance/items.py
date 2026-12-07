"""各项验收。每一项自己准备前提、自己判定，可以单独重跑。

编号从 21 起，与 COA 的 1 到 12 不重。一项里任何一步抛异常就是 ``fail``；任何一部分没做就是 ``not-run``，
不会记成 ``pass``。检查的名字是稳定的，上层可以按名字断言。

哪一项会改什么，见 ``PLAN``（演练模式打印的就是它）和 ``integration/acceptance/README.md``。
"""

from __future__ import annotations

import datetime
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from coa_wiring.guard import Identifiers

from . import backups, identity, idp
from .aws import Directory, parameter_value, parameter_version
from .console import (
    CROSS_SITE,
    DATA_AUTHORIZE_PATH,
    DIRECT_COA_PREFIX,
    LOGIN_CLIENT,
    NO_IDENTITY,
    OIDC_CALLBACK_PATH,
    SIGN_IN_FIRST,
    Console,
    ConsoleError,
)
from .evidence import Item, Masker, Run, State, skip
from .http import Agent, Transport

ADMIN_USER_VARIABLE = "E2E_ADMIN_USER"  # 与 COA 的验收同名：身份源里第一个管理员的登录名
ADMIN_PASSWORD_VARIABLE = "E2E_ADMIN_PASSWORD"  # 它登录用的密码；首次登录时是它将要选定的密码
MIN_PASSWORD = 12  # realm 对用户自选密码的要求

#: 控制台内置的应急管理员的用户名（launchpad/backend/app/core/config.py 的 BUILTIN_ADMIN_USERNAME，
#: 生产模式不接受别的名字）。身份源里的 admin 是第一个管理员，是另一个人：它经统一登录进控制台，账号名就是 admin。
BUILTIN_ADMIN_USERNAME = "local-admin"
BUILTIN_ADMIN, FIRST_ADMIN, NEW_USER, DISABLE, MODEL, AGENT, COA_TOOLS, DATA_PAGES, KILLSWITCH, LIMITS, BACKUPS = range(21, 32)
(SIGN_OUT, EXPIRY, TOKEN_MIXING, IDP_SURFACE, CONCURRENT, MEMBERS, NO_GRANT, PROTECTION, HOST_SURFACE, PLATFORM, SERVICE_TOKEN,
 AGENT_QUESTIONS) = range(32, 44)

TITLES: dict[int, str] = {
    BUILTIN_ADMIN: "Built-in administrator: emergency sign-in with the local form, sign-out ends the session",
    FIRST_ADMIN: "Unified sign-in: the first administrator replaces the temporary password and reaches the console",
    NEW_USER: "Unified sign-in: a new user's first sign-in waits for approval, then signs in as a member",
    DISABLE: "Unified sign-in: disabling the account at the identity provider ends its session and its /v1 access credential",
    MODEL: "Model provider: registered, credential configured, the model answers",
    AGENT: "Agent: create one, deploy it, one turn with a model answer, delete it",
    COA_TOOLS: "COA through the gateway: each of the six tools once, the calls that must be refused, and for whom a call is carried out",
    DATA_PAGES: "Data pages in the console: COA's API answers the console session; no token reaches the browser, and who is refused",
    KILLSWITCH: "COA through the gateway: kill switch (disabled refuses, enabled works again)",
    LIMITS: "COA through the gateway: rate limits (read back, burst refused, restored)",
    BACKUPS: "Backups: COA's data stores can be restored to a recent point in time",
    SIGN_OUT: "Unified sign-in: signing out on either side ends the console session, and the data pages with it",
    EXPIRY: "Unified sign-in: an expired account is refused at once, the data pages included, and signing in again does not help",
    TOKEN_MIXING: "Unified sign-in: the console session and a /v1 access credential each open only what they are for; neither opens COA's entry",
    IDP_SURFACE: "Identity provider: no admin console, nobody gets in by registering (no registration, or an application "
                 "that waits for approval), lockout after repeated wrong passwords",
    CONCURRENT: "Unified sign-in: a class signs in at once from one address and nobody is throttled",
    MEMBERS: "Boundaries: members do not reach each other's keys, a revoked workspace is gone at the next request, who may build agents",
    NO_GRANT: "Boundaries: a console user without any COA grant sees no data and no platform page of COA, console administrators included",
    PROTECTION: "Protection: termination protection, the host's data volume, the fixed addresses, log retention, retained secrets (read back)",
    HOST_SURFACE: "Boundaries: the console host is open on the console's port only and its role is not an administrator's (read back)",
    PLATFORM: "Platform: an agent with a gateway tool (the COA target) and memory answers, its trace appears, members do not see each other's sessions",
    SERVICE_TOKEN: "COA service identity: the token's claims (subject, audience, no groups, no e-mail, five minutes)",
    AGENT_QUESTIONS: "COA through agents: both harness templates answer the fixture's questions with the COA tools",
}
#: 一轮的顺序。会让别人短暂用不了 COA 工具的两项（切断开关、限额）放在后面；内置管理员那一项在最后：
#: 它的登出会结束内置管理员的**所有**会话，包括 COA 那一轮用来批准账号的和操作者自己浏览器里的，
#: 所以排在别的都做完之后（总编排里 COA 的一轮也在它之前跑完）。
ROUND = [FIRST_ADMIN, NEW_USER, DISABLE, SIGN_OUT, EXPIRY, TOKEN_MIXING, IDP_SURFACE, CONCURRENT, MEMBERS, NO_GRANT,
         MODEL, AGENT, PLATFORM, COA_TOOLS, SERVICE_TOKEN, AGENT_QUESTIONS, DATA_PAGES, BACKUPS, PROTECTION, HOST_SURFACE,
         KILLSWITCH, LIMITS, BUILTIN_ADMIN]
#: 独占：跑的时候所有经这个网关调 COA 的调用短暂受限或失败。
EXCLUSIVE = {KILLSWITCH, LIMITS}
#: 分阶段验收（部署走到 4b，接线和数据页面还没接通）：哪些项整项依赖它，哪些项只有一部分依赖它。
#: 42 也在里面：服务身份的客户端建出来是停用的，接线那一步启用它之后才发得出令牌（接线之前是 401 invalid_client）。
NEED_WIRING = (COA_TOOLS, SERVICE_TOKEN, KILLSWITCH, LIMITS, AGENT_QUESTIONS)
PARTLY_NEED_WIRING = (PROTECTION, PLATFORM)  # 41：挂 COA 的工具问数据的那一轮
NEED_DATA_PAGES = (DATA_PAGES, NO_GRANT)
#: 点名一个数据域的项：经网关读数据的三项（接线工具的那几步每次调用都点名它）和读数据页面的两项。
#: 别的项不读它。刚装完的环境接好了线、还没有数据域，那时这五项之外的都能跑。
NEED_NAMESPACE = (COA_TOOLS, KILLSWITCH, LIMITS, DATA_PAGES, NO_GRANT)
PARTLY_NEED_DATA_PAGES = (NEW_USER, DISABLE, SIGN_OUT, EXPIRY, TOKEN_MIXING)
PARTLY_NEED_END_USER_IDENTITY = (COA_TOOLS,)  # 27 的后一半："这一次是替谁做的"
PARTLY_SIGN_THE_BUILTIN_ADMIN_OUT = (BUILTIN_ADMIN,)  # 21 的最后三条：内置管理员登出一次，它在别处的会话也都失效

#: 读自己的授权：COA 对每个已登录的主体都放行的唯一一个接口（处理函数只认 ``me``）。
OWN_GRANTS_PATH = "/principals/me/grants"
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.")

QUESTION = "What is 17 + 25? Reply with the number only."
ANSWER = "42"


@dataclass
class Deps:
    """这一轮要用的客户端和时钟。单元测试里全部换成假的。"""

    transport: Transport
    ssm: Any
    lambda_: Any
    secrets: Any
    #: 在本进程里跑接线工具的一步：``(参数列表) -> (退出码, 结果文档)``。
    wiring: Callable[[list[str]], tuple[int, dict[str, Any]]]
    now: Callable[[], datetime.datetime]
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]
    environ: Mapping[str, str]
    log: Callable[[str], None] = field(default=lambda message: None)
    #: 只读的 AWS 客户端，按服务名取（备份那一项用：cloudformation、dynamodb、rds、neptune）。
    aws: Callable[[str], Any] = field(default=lambda service: (_ for _ in ()).throw(RuntimeError(f"no AWS client for {service}")))


def new_password(length: int = 28) -> str:
    """这一轮自己建的账号要选的密码。只活在本进程里。"""
    return "Aa1-" + secrets.token_urlsafe(length)


class _SteadyAdmin:
    """``Context.admin()`` 给出的东西：用起来就是一个 ``Console``，每次取它的方法时先确认会话还在。"""

    def __init__(self, ctx: "Context") -> None:
        self._ctx = ctx

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ctx._live_admin(), name)


class Context:
    """一轮运行里各项共用的东西。"""

    def __init__(self, args: Any, ids: Identifiers, deps: Deps, run: Run, masker: Masker) -> None:
        self.args, self.ids, self.deps, self.run, self.masker = args, ids, deps, run, masker
        self.state = State(run)
        self.console_url = args.console_url.rstrip("/")
        self.issuer = args.issuer.rstrip("/")
        deployment = f"{ids.coa_prefix}-{ids.coa_env}"
        self.directory = Directory(
            deps.lambda_, deps.secrets, ids.initializer_function,
            user_secret_prefix=f"{deployment}-idp/users/", initial_admin_secret=f"{deployment}-idp/initial-admin-password",
            applications_function=f"{deployment}-idp-applications",
        )
        self._admin: Console | None = None
        self._admin_password: str | None = None
        self._data_base: str | None = None
        #: 操作者说明的"还没有"：理由，或 ``None``（有）。
        self.no_wiring: str | None = (getattr(args, "without_coa_wiring", None) or "").strip() or None
        self.no_data_pages: str | None = (getattr(args, "without_data_pages", None) or "").strip() or None
        self.no_end_user: str | None = (getattr(args, "without_end_user_identity", None) or "").strip() or None
        self.keep_admin_sessions: str | None = (getattr(args, "keep_builtin_admin_sessions", None) or "").strip() or None
        #: 这一轮以一个测试管理员登录（环境变量里的不是第一个管理员）；这一轮不跑独占的两项。理由，或 ``None``。
        self.test_admin: str | None = (getattr(args, "test_administrator", None) or "").strip() or None
        self.no_exclusive: str | None = (getattr(args, "without_exclusive_items", None) or "").strip() or None

    # ---- 会话 ----

    def new_console(self) -> Console:
        """一个新的浏览器会话（空的 Cookie 罐）。"""
        return Console(Agent(self.deps.transport), self.console_url, self.args.console_workspace)

    def admin_password(self) -> str:
        if self._admin_password is None:
            self._admin_password = parameter_value(self.deps.ssm, self.args.console_password_parameter)
            self.masker.add(self._admin_password)
        return str(self._admin_password)

    def admin(self) -> Console:
        """内置管理员的会话。它在任何一处登出一次，所有内置管理员的会话都失效（别人也在用它时，一项跑到一半、
        等部署的十几分钟里就会遇到），所以返回的不是某一个会话，而是每次调用前都先看一眼、失效就重新登录的那一个。"""
        return _SteadyAdmin(self)  # type: ignore[return-value]

    def _live_admin(self) -> Console:
        if self._admin is not None and self._admin.auth_status().get("authenticated") is True:
            return self._admin
        console = self.new_console()
        answer = console.login_local(self.args.console_user, self.admin_password())
        if answer.status != 200:
            raise ConsoleError(f"内置管理员登录: HTTP {answer.status}" + (f" ({answer.code})" if answer.code else ""))
        self._admin = console
        return console

    # ---- 这一轮的名字 ----

    def member(self, tag: str = "") -> str:
        """这一轮的一个成员的地址；``tag`` 区分同一轮里的几个。"""
        return f"lpcoa-acc-{self.run.run_id}{'-' + tag if tag else ''}@example.com"

    @property
    def member_email(self) -> str:
        return self.member()

    def applicant(self, tag: str) -> str:
        """这一轮在身份源的申请页上自己申请的一个账号的登录名（申请没有邮箱，按登录名认）。"""
        return f"lpcoa-acc-{self.run.run_id}-{tag}"

    def placeholder_email(self, login: str) -> str:
        """没有邮箱的账号被批准之后，身份源给它的地址（coa/docs/cn/interfaces/idp.md §8）。"""
        return f"{login}@{self.issuer.rsplit('/', 1)[-1]}.invalid"

    @property
    def agent_name(self) -> str:
        return f"lpacc-{self.run.run_id}"

    @property
    def key_name(self) -> str:
        return f"lpcoa-acc-{self.run.run_id}"

    def first_admin(self) -> tuple[str, str, str]:
        """（登录名，密码，邮箱）。前两样只从环境变量取。"""
        user = (self.deps.environ.get(ADMIN_USER_VARIABLE) or "").strip()
        password = self.deps.environ.get(ADMIN_PASSWORD_VARIABLE) or ""
        if not user or not password:
            skip(f"{ADMIN_USER_VARIABLE} / {ADMIN_PASSWORD_VARIABLE} are not set: the first administrator's login name and password")
        self.masker.add(password)
        if self.args.first_admin_email:
            email = self.args.first_admin_email
        elif "@" in user:
            email = user
        else:  # 只给了登录名的管理员，身份源给它的地址（coa/docs/cn/interfaces/idp.md §8）
            email = f"{user}@{self.issuer.rsplit('/', 1)[-1]}.invalid"
        return user, password, email.lower()

    def item(self, number: int) -> Item:
        return Item(self.run, number, TITLES[number], self.masker, target_note=f"issuer {self.issuer}")

    # ---- 分阶段：还没有的东西 ----

    def not_ready_for(self, number: int) -> str | None:
        """这一项整项依赖的东西还没有：返回理由（这一项不执行，记 not-run）。"""
        if self.no_wiring and number in NEED_WIRING:
            return f"COA is not wired to the gateway yet: {self.no_wiring}"
        if self.no_data_pages and number in NEED_DATA_PAGES:
            return f"the data pages are not connected yet: {self.no_data_pages}"
        if self.test_admin and number == FIRST_ADMIN:  # 这一项验的是第一个管理员自己的临时密码和首次登录，别的账号替不了
            return f"this round signs in as a test administrator, not as the first administrator: {self.test_admin}"
        if self.no_exclusive and number in EXCLUSIVE:
            return f"the items that take COA away from everybody for a moment are not run in this round: {self.no_exclusive}"
        return None

    def _part(self, it: Item, reason: str | None, what: str) -> bool:
        if reason is None:
            return True
        said = f"{what}: {reason}"
        if said not in it._incomplete:  # 一项里说一次就够
            it.incomplete(said)
        return False

    def data_pages(self, it: Item) -> bool:
        """这一项里依赖数据页面的那一部分做不做。不做时这一项记 not-run（做了的检查照样留在结果里）。"""
        return self._part(it, self.no_data_pages, "the part that needs the data pages was not run")

    def end_user_identity(self, it: Item) -> bool:
        return self._part(it, self.no_end_user, "the part that needs the end user's identity on COA calls was not run")

    def admin_sign_out(self, it: Item) -> bool:
        """内置管理员登出的那三条做不做：它登出一次，别人正在用的它的会话也都失效。"""
        return self._part(it, self.keep_admin_sessions, "the built-in administrator was not signed out (its other sessions stay)")

    def wired(self, it: Item) -> bool:
        return self._part(it, self.no_wiring, "the part that needs COA's service runtime was not run")

    # ---- 身份源里开一个成员，直到它在控制台里可用 ----

    def open_account(self, tag: str = "") -> idp.Account:
        """在身份源开户（或重发临时密码；上一轮停用过的再启用），返回带临时密码的账号。"""
        email = self.member(tag)
        self.remember("members", email)  # 先记下再开户：开到一半出错，清理时也找得到它
        temporary = self.directory.add_user(email)
        self.masker.add(temporary)
        account = idp.Account(email, temporary, new_password())
        self.masker.add(account.new_password)
        if not tag:
            self.state.set("member", {"email": email})
        return account

    def remember(self, key: str, value: Any) -> None:
        """往状态文件的一个清单里记一样这一轮建的东西（清理时照着删）。"""
        listed = list(self.state.get(key) or [])
        if value not in listed:
            self.state.set(key, [*listed, value])

    def paired(self, it: Any, session: Console, account: idp.Account, name: str) -> str:
        """给 ``session`` 这位成员配一枚 /v1 访问凭证：程序发起，成员在控制台确认并在身份源重输一次密码，程序取走。

        确认这一步是两条检查：先试着不输密码（去掉授权地址里要求重新认证的两个参数，让身份源拿刚登录的会话直接答复）——
        控制台必须不确认，程序必须还在等；再照常确认，身份源必须真的再问一次密码（``prompt=login``）。
        否则一次网页会话就能换出 7 天的凭证。凭证记进这一轮的清理名单，不进任何输出。"""
        opened = session.pairing_start(name)
        skipped = session.pairing_approve(str(opened["user_code"]), account, self.issuer, password=False)
        waiting = session.pairing_collect(str(opened["device_code"]))
        it.check("credential.not_confirmed_by_an_authentication_the_browser_already_had",
                 (skipped.kind == "form-shown" or (skipped.kind, skipped.code) == ("refused", "api_access.password_not_entered"))
                 and waiting.status == 202, {**skipped.brief(), "the program afterwards": waiting.status})
        # 身份源记认证时间精确到秒，控制台要求这次认证严格晚于它见过的上一次：真人重输密码不会和刚才的登录落在
        # 同一秒，这个驱动会——等过这一秒再确认
        self.deps.sleep(1.1)
        outcome = session.pairing_approve(str(opened["user_code"]), account, self.issuer)
        it.require("credential.confirmed_only_with_the_password_entered_again",
                   outcome.kind == "confirmed" and outcome.form_shown and (outcome.prompt, outcome.max_age) == ("login", "0"), outcome.brief())
        collected = session.pairing_collect(str(opened["device_code"]))
        document = collected.json() if collected.status == 200 else None
        it.require("credential.handed_to_the_program", isinstance(document, dict) and bool(document.get("access_token")), {"status": collected.status})
        assert isinstance(document, dict)
        credential = str(document["access_token"])
        self.masker.add(credential)
        self.remember("api_credentials", {"id": document.get("credential_id"), "name": name})
        again = session.pairing_collect(str(opened["device_code"]))
        it.check("credential.handed_over_once", again.status == 404, {"second collection": again.status})
        return credential

    def ready_member(self, tag: str) -> tuple[Console, idp.Account, dict[str, Any]]:
        """一个已经批准、已经登录的成员：（它的会话，它的账号，它在控制台里的那一行）。每次调用重新开户、重新登录。"""
        email = self.member(tag)
        admin = self.admin()
        stale = admin.find_user(email)
        if stale is not None and stale.get("status") == "disabled":
            self.approve(stale["id"])
        if stale is not None and (stale.get("state") == "expired" or stale.get("days_remaining") == 0):
            # 上一次跑到一半断了（比如后端正好重启），账号留在"已到期"：先延回去，否则它登不进来
            admin.patch_user(stale["id"], {"extend_days": 7})
        account = self.open_account(tag)
        session = self.new_console()
        result = session.sso_sign_in(account, self.issuer)
        if result.kind == "pending":
            row = admin.find_user(email)
            if row is None:
                raise ConsoleError(f"{email} 登录后控制台里没有它的账号")
            self.approve(row["id"])
            result = session.sso_sign_in(account, self.issuer)
        if result.kind != "console":
            raise ConsoleError(f"{email} 没有登录进控制台：{result.kind} {result.code}")
        row = admin.find_user(email)
        if row is None:
            raise ConsoleError(f"控制台里没有 {email} 的账号")
        return session, account, row

    def data_base(self) -> str:
        """数据页面的请求要去的前缀（控制台地址上的一个路径，取自运行时配置）。"""
        if self._data_base is None:
            self._data_base = self.new_console().data_endpoint()
        return self._data_base

    def own_grants(self, session: Console, **how: Any) -> Any:
        """这个会话的人经控制台地址读"自己的 COA 授权"。COA 对每个已登录的人都答 200（没有授权时是空列表），
        所以它分得清"控制台没有放行"（401、403）和"放行了、只是这个人没有授权"。"""
        return session.data_api(self.data_base(), OWN_GRANTS_PATH, **how)

    def approve(self, user_id: str) -> dict[str, Any]:
        body = {"status": "active", "workspace_ids": [self.args.console_workspace]}
        return self.admin().patch_user(user_id, body)

    def poll(self, done: Callable[[], bool], timeout: float, interval: float) -> float | None:
        """每隔 ``interval`` 秒看一次，直到 ``done()``；返回用了多少秒，超时返回 ``None``。"""
        started = self.deps.monotonic()
        while True:
            if done():
                return round(self.deps.monotonic() - started, 1)
            if self.deps.monotonic() - started >= timeout:
                return None
            self.deps.sleep(interval)


# ---- 21 内置管理员应急登录 -----------------------------------------------------------------


def builtin_admin(ctx: Context) -> None:
    user = ctx.args.console_user
    with ctx.item(BUILTIN_ADMIN) as it:
        anonymous = ctx.new_console()
        status = anonymous.auth_status()
        it.check(
            "anonymous.must_sign_in",
            status.get("auth_required") is True and status.get("authenticated") is False,
            {key: status.get(key) for key in ("auth_required", "authenticated", "sso_login_url")},
        )
        it.check("anonymous.api_refused", anonymous.status_of("/api/agents") == 401)
        wrong = anonymous.login_local(user, new_password())
        it.check(
            "local_form.wrong_password_refused",
            wrong.status == 401 and wrong.code == "auth.invalid_credentials",
            {"status": wrong.status, "code": wrong.code},
        )

        session = ctx.new_console()
        answer = session.login_local(user, ctx.admin_password())
        it.require("local_form.signs_in", answer.status == 200, {"status": answer.status, "code": answer.code})
        status = session.auth_status()
        it.check(
            "session.is_the_builtin_administrator",
            status.get("authenticated") is True and status.get("username") == user
            and status.get("role") == "admin" and status.get("user_id") is None,
            {key: status.get(key) for key in ("authenticated", "username", "role", "user_id")},
        )
        it.check("session.reaches_the_users_api", session.status_of("/api/users") == 200)
        cookie = session.session_cookie()
        it.require("session.cookie_set", cookie is not None)
        assert cookie is not None
        facts = cookie.facts()
        it.check(
            "session.cookie_attributes",
            facts["httpOnly"] and facts["secure"] and facts["sameSite"] == "lax" and facts["path"] == "/api"
            and 0 < (facts["maxAge"] or 0) <= 8 * 3600 and not facts["looksLikeAToken"],
            facts,
        )

        if ctx.admin_sign_out(it):
            answer_out = session.logout()  # 内置管理员登出一次，它的所有会话都失效；ctx.admin() 下次用之前会重新登录
            it.check("sign_out.stays_on_the_console", not answer_out.get("logout_url"), {"logout_url": bool(answer_out.get("logout_url"))})
            it.check("sign_out.cookie_cleared", session.session_cookie() is None)
            replay = ctx.new_console()
            replay.agent.put_cookie(ctx.console_url, cookie)
            it.check("sign_out.old_cookie_refused", replay.status_of("/api/users") == 401)
        it.highlight("not covered here", "the same sign-in while the identity provider is stopped (a manual, exclusive drill)")


# ---- 22 第一个管理员首次登录改密码 ---------------------------------------------------------


def console_name_of(login: str) -> str:
    """控制台给一个身份源账号起的用户名（没有重名时）：登录名本身；登录名是邮箱时取 @ 前面，去掉规则不允许的字符
    （launchpad/backend/app/services/users.py 的 derive_username）。"""
    return re.sub(r"[^A-Za-z0-9._-]", "", login.split("@", 1)[0]).lstrip("._-")[:28]


def first_admin(ctx: Context) -> None:
    with ctx.item(FIRST_ADMIN) as it:
        user, chosen, email = ctx.first_admin()
        temporary = ctx.directory.initial_admin_password()
        ctx.masker.add(temporary)
        visitor = ctx.new_console()
        if ctx.args.first_admin_login:
            if len(chosen) < MIN_PASSWORD:
                raise ValueError(f"{ADMIN_PASSWORD_VARIABLE} is the password the administrator will choose: at least {MIN_PASSWORD} characters")
            account = idp.Account(user, temporary, chosen)
            result = visitor.sso_sign_in(account, ctx.issuer)
            it.check("first_sign_in.new_password_demanded", result.password_changed, result.brief())
        else:
            try:
                stale = ctx.new_console().sso_sign_in(idp.Account(user, temporary), ctx.issuer)
            except idp.NewPasswordRequired as never:
                raise RuntimeError(
                    "the temporary password still signs in: the first administrator has never signed in. "
                    "Run this item with --first-admin-login (it then chooses E2E_ADMIN_PASSWORD)"
                ) from never
            it.check("temporary_password.no_longer_signs_in", stale.kind == "idp-refused", stale.brief())
            account = idp.Account(user, chosen)
            result = visitor.sso_sign_in(account, ctx.issuer)
            it.check("chosen_password.signs_in", result.kind in ("console", "pending") and not result.password_changed, result.brief())
        _authorization_checks(ctx, it, result.authorization or {})

        admin = ctx.admin()
        if result.kind == "pending":
            row = admin.find_user(email)
            it.require("console.first_sign_in_waits_for_approval", row is not None and row.get("status") == "pending", _row(row))
            assert row is not None
            ctx.approve(row["id"])
            it.highlight("console account", "created by this run's sign-in, approved by the built-in administrator")
            result = visitor.sso_sign_in(account, ctx.issuer)
        it.require("console.signed_in", result.kind == "console", result.brief())
        status = visitor.auth_status()
        it.check(
            "console.session_is_the_provider_account",
            status.get("authenticated") is True and str(status.get("email", "")).lower() == email and bool(status.get("user_id")),
            {key: status.get(key) for key in ("authenticated", "username", "role")},
        )
        it.check(
            "console.name_is_not_the_builtin_administrators",
            status.get("username") != ctx.args.console_user,
            {"username": status.get("username"), "builtin": ctx.args.console_user},
        )
        # 控制台里的账号名就是登录名（admin 就是 admin）：内置管理员叫 local-admin，不占这个名字，不会出现 admin-2
        expected = console_name_of(user)
        it.check("console.name_is_the_login_name", status.get("username") == expected,
                 {"username": status.get("username"), "login name": user, "expected": expected})
        it.observe("console role of the first administrator (the provider's Admin group gives none)", status.get("role"))
        if ctx.args.first_admin_login:
            again = ctx.new_console().sso_sign_in(idp.Account(user, temporary), ctx.issuer)
            it.check("temporary_password.no_longer_signs_in", again.kind == "idp-refused", again.brief())


def _authorization_checks(ctx: Context, it: Item, facts: dict[str, str]) -> None:
    """控制台发给身份源的授权请求：授权码流程、PKCE、精确的回调地址、不带密钥。"""
    expected = {
        "endpoint_under_issuer": facts.get("endpoint", "").startswith(ctx.issuer + "/"),
        "response_type": facts.get("response_type") == "code",
        "client_id": facts.get("client_id") == LOGIN_CLIENT,
        "pkce": facts.get("code_challenge_method") == "S256" and facts.get("has_code_challenge") == "True",
        "redirect_uri": facts.get("redirect_uri") == ctx.console_url + OIDC_CALLBACK_PATH,
        "no_client_secret": facts.get("has_client_secret") == "False",
    }
    it.check("authorization_request.shape", all(expected.values()), {**facts, "failed": [k for k, ok in expected.items() if not ok]})


def _row(row: dict[str, Any] | None) -> Any:
    return None if row is None else {key: row.get(key) for key in ("username", "role", "status", "workspaces")}


# ---- 23 新用户首次登录等批准 ---------------------------------------------------------------


def new_user(ctx: Context) -> None:
    email = ctx.member_email
    with ctx.item(NEW_USER) as it:
        admin = ctx.admin()
        stale = admin.find_user(email)
        if stale is not None:  # 重跑：要再看一次"首次登录"，先删掉上一次留下的账号
            # 先身份源、后控制台：控制台删账号时连身份源的一起删，而这个账号是管理函数开的，身份源不让
            # 控制台删它（409 users.identity_kept，两边都不动）。身份源里先没有了，控制台就只删自己这一行。
            ctx.directory.delete_user(email)
            admin.delete_user(stale["id"])
        account = ctx.open_account()
        temporary = account.password
        member = ctx.new_console()
        first = member.sso_sign_in(account, ctx.issuer)
        it.check("identity_provider.temporary_password_replaced", first.password_changed, first.brief())
        it.require("first_sign_in.waits_for_approval", first.kind == "pending", first.brief())
        _authorization_checks(ctx, it, first.authorization or {})
        status = member.auth_status()
        it.check("first_sign_in.no_session", status.get("authenticated") is False and member.status_of("/api/agents") == 401)
        if ctx.data_pages(it):
            waiting = ctx.own_grants(member)
            it.check("first_sign_in.data_pages_refused_while_pending", (waiting.status, waiting.code) == (401, SIGN_IN_FIRST), outcome(waiting))
        row = admin.find_user(email)
        it.require(
            "console.pending_member_row",
            row is not None and row.get("status") == "pending" and row.get("role") == "member",
            _row(row),
        )
        assert row is not None
        it.check(
            "console.row_has_no_credential_fields",
            not {"password_hash", "failed_logins", "locked_until", "idp_subject"} & set(row),
            sorted(row),
        )
        local = ctx.new_console().login_local(email, account.password)
        it.check("local_form.refuses_a_provider_account", local.status == 401, {"status": local.status, "code": local.code})

        approved = ctx.approve(row["id"])
        it.check(
            "approval.activates_with_a_workspace",
            approved.get("status") == "active" and ctx.args.console_workspace in (approved.get("workspaces") or []),
            _row(approved),
        )
        second = member.sso_sign_in(account, ctx.issuer)
        it.require("after_approval.signs_in", second.kind == "console", second.brief())
        status = member.auth_status()
        it.check(
            "after_approval.session_is_the_member",
            status.get("authenticated") is True and status.get("role") == "member"
            and str(status.get("email", "")).lower() == email and status.get("user_id") == row["id"],
            {key: status.get(key) for key in ("authenticated", "username", "role")},
        )
        it.check(
            "after_approval.member_routes_only",
            (member.status_of("/api/agents"), member.status_of("/api/users")) == (200, 403),
        )
        if ctx.data_pages(it):
            allowed = ctx.own_grants(member)
            it.check("after_approval.data_pages_answer_the_member", answers(allowed), outcome(allowed))
        cookie = member.session_cookie()
        it.check(
            "after_approval.cookie_attributes",
            cookie is not None and cookie.facts()["httpOnly"] and cookie.facts()["secure"]
            and cookie.facts()["path"] == "/api" and not cookie.facts()["looksLikeAToken"],
            cookie.facts() if cookie else None,
        )
        it.check(
            "console_cookie.not_sent_to_the_identity_provider",
            "launchpad_session" not in [c.name for c in member.agent.cookies(ctx.issuer + "/protocol/openid-connect/auth")],
        )
        again = ctx.new_console().sso_sign_in(idp.Account(email, temporary), ctx.issuer)
        it.check("identity_provider.temporary_password_no_longer_signs_in", again.kind == "idp-refused", again.brief())


# ---- 24 停用后会话和访问凭证失效 -----------------------------------------------------------


def disable(ctx: Context) -> None:
    email = ctx.member_email
    with ctx.item(DISABLE) as it:
        admin = ctx.admin()
        stale = admin.find_user(email)
        if stale is not None and stale.get("status") == "disabled":  # 上一次跑到了停用：先恢复
            ctx.approve(stale["id"])
        account = ctx.open_account()
        member = ctx.new_console()
        result = member.sso_sign_in(account, ctx.issuer)
        if result.kind == "pending":
            row = admin.find_user(email)
            it.require("setup.pending_row", row is not None, _row(row))
            assert row is not None
            ctx.approve(row["id"])
            result = member.sso_sign_in(account, ctx.issuer)
        it.require("setup.member_signed_in", result.kind == "console", result.brief())
        credential = ctx.paired(it, member, account, ctx.key_name)
        it.require("before.session_and_credential_work", (member.status_of("/api/agents"), member.v1_status(credential)) == (200, 200))
        if ctx.data_pages(it):
            it.require("before.data_pages_answer", answers(ctx.own_grants(member)))

        answer = ctx.directory.disable_user(email)
        it.require("identity_provider.disabled", answer.get("found") is True and answer.get("enabled") is False, answer)
        seen = ctx.directory.get_user(email)
        it.check("identity_provider.reads_back_disabled", seen.get("exists") is True and seen.get("enabled") is False, seen)

        wait, interval = ctx.args.disable_wait_seconds, ctx.args.poll_seconds
        session_after = ctx.poll(lambda: member.status_of("/api/agents") == 401, wait, interval)
        it.check("after.session_refused", session_after is not None, f"within {wait} s" if session_after is None else f"{session_after} s")
        credential_after = ctx.poll(lambda: member.v1_status(credential) == 401, wait, interval)
        it.check("after.credential_refused", credential_after is not None, f"within {wait} s" if credential_after is None else f"{credential_after} s")
        if ctx.data_pages(it):
            data_after = ctx.poll(lambda: ctx.own_grants(member).status == 401, wait, interval)
            it.check("after.data_pages_refused", data_after is not None, f"within {wait} s" if data_after is None else f"{data_after} s")
        it.highlight("seconds until the session was refused", session_after)
        it.highlight("seconds until the /v1 access credential was refused (measured after the session)", credential_after)
        row = ctx.admin().find_user(email)
        it.check("after.console_account_disabled", row is not None and row.get("status") == "disabled", _row(row))
        again = ctx.new_console().sso_sign_in(account, ctx.issuer)
        it.check("after.identity_provider_refuses_a_new_sign_in", again.kind == "idp-refused", again.brief())


# ---- 25 模型提供方 -------------------------------------------------------------------------


def _model_row(registry: dict[str, Any], provider: str, api_model_name: str) -> dict[str, Any] | None:
    models = registry.get("models") or []
    return next((m for m in models if m.get("provider") == provider and m.get("api_model_name") == api_model_name), None)


def model_provider(ctx: Context) -> None:
    name, model_name = ctx.args.model_provider_name, ctx.args.model_name
    env = ctx.ids.launchpad_env
    # 提供方读密钥的参数：部署时指定了已有的参数就是它（控制台只读它），否则是这套环境自己的那一个
    named = ctx.args.model_key_parameter
    key_parameter = named or f"launchpad-{name}-{env}-api-key"
    with ctx.item(MODEL) as it:
        admin = ctx.admin()
        registry = admin.model_registry()
        provider = next((p for p in registry.get("providers") or [] if p.get("name") == name), None)
        if provider is None:
            body = {
                "name": name, "kind": ctx.args.model_provider_kind, "label": name, "base_url": ctx.args.model_base_url,
                "credential_ssm_parameter": key_parameter, "scope": "workspace",
            }
            provider = admin.create_provider(body)
            ctx.state.set("provider_registered_by_this_run", name)
            it.highlight("provider", "registered by this run (it stays: it is the environment's provider)")
        else:
            it.highlight("provider", "was already registered")
        it.check("provider.address", provider.get("base_url") == ctx.args.model_base_url, {"base_url": provider.get("base_url")})
        it.check(
            "provider.credential_names_carry_the_environment",
            provider.get("credential_provider") == f"launchpad-{name}-{env}"
            and (named is not None or provider.get("credential_ssm_parameter") == key_parameter),
            {key: provider.get(key) for key in ("credential_provider", "credential_ssm_parameter")},
        )
        if named is not None:
            it.check("provider.reads_the_parameter_the_deployment_named", provider.get("credential_ssm_parameter") == named,
                     {"the provider reads": provider.get("credential_ssm_parameter"), "the deployment named": named})
        it.check("provider.enabled_and_shared", provider.get("enabled") is True and provider.get("scope") == "workspace",
                 {key: provider.get(key) for key in ("enabled", "scope")})
        fresh = not provider.get("configured")
        if fresh:
            credential = admin.register_credential(provider["id"])
            it.check("provider.credential_registered", credential.get("configured") is True, credential)
        # 密钥的参数之后换过值（重新存过）：控制台自己探测用的是参数现在的值，Agent 运行时用的却是登记时抄进
        # 凭据提供方的那一份。按版本号比（只读元数据），落后就让主机重登一次
        current = parameter_version(ctx.deps.ssm, str(provider.get("credential_ssm_parameter")))
        if not fresh and current is not None and provider.get("key_version") != current:
            again = admin.register_credential(provider["id"])
            fresh = True
            it.check("provider.registered_key_is_the_parameters_current_one", again.get("configured") is True and again.get("key_version") == current,
                     {"registered from version": provider.get("key_version"), "the parameter is at version": current,
                      **{key: again.get(key) for key in ("configured", "rotated", "key_version")}})
        probe = admin.probe_provider(provider["id"])
        if probe.get("state") != "ok" and not fresh:
            # 凭据是早先登记的：密钥的参数之后可能换过值（比如上一次存错了）。让主机按参数现在的值重登一次，再探测
            again = admin.register_credential(provider["id"])
            it.observe("the first probe failed with a credential registered earlier; the host registered it again from its parameter",
                       {"first probe": probe.get("error"), **{key: again.get(key) for key in ("configured", "rotated", "key_version")}})
            probe = admin.probe_provider(provider["id"])
        it.check("provider.reachable_and_authenticated", probe.get("state") == "ok",
                 {key: probe.get(key) for key in ("state", "error", "latency_ms")})
        it.observe("models the provider lists", probe.get("models_seen"))

        row = _model_row(admin.model_registry(), name, model_name)
        if row is None:
            answer = admin.create_model(provider["id"], model_name)
            it.require("model.added_after_a_probe", answer.status == 201, {"status": answer.status, "code": answer.code})
            row = answer.json()
            it.highlight("model", "added by this run (it stays)")
        assert row is not None
        probed = admin.probe_model(provider["id"], row["id"])
        findings = probed.get("findings") or {}
        it.check("model.answers_a_chat_request", findings.get("exists") is True,
                 {"findings": findings, "errors": probed.get("errors"), "latency_ms": probed.get("latency_ms")})
        it.check("model.calls_tools", findings.get("tools") is True, {"tools": findings.get("tools")})
        it.check("model.enabled", row.get("enabled") is True)
        it.highlight("model id", row.get("model_id"))


# ---- 26 建 Agent 跑一轮 --------------------------------------------------------------------


def agent(ctx: Context) -> None:
    name = ctx.agent_name
    with ctx.item(AGENT) as it:
        admin = ctx.admin()
        row = _model_row(admin.model_registry(), ctx.args.model_provider_name, ctx.args.model_name)
        it.require("model.in_the_catalog", row is not None and row.get("enabled") is True,
                   f"{ctx.args.model_provider_name} / {ctx.args.model_name}: run item {MODEL} first")
        assert row is not None
        old = admin.agent_by_name(name)
        if old is not None:  # 重跑：上一次留下的同名 Agent 先删
            admin.delete_agent(old["id"])
        spec = {
            "name": name, "method": "harness", "harness_template": ctx.args.agent_harness_template,
            "model_id": row["model_id"], "system_prompt": "You are a concise assistant. Answer in one short sentence.",
            "memory": {"short_term": False, "long_term": False},
        }
        created = admin.create_agent(spec)
        agent_id = created["agent"]["id"]
        ctx.state.set("agent", {"id": agent_id, "name": name})
        it.highlight("agent", f"{name} ({ctx.args.agent_harness_template} harness, model {row['model_id']})")

        last: dict[str, Any] = {}

        def settled() -> bool:
            answer = admin.get_agent(agent_id)
            document = answer.json() if answer.status == 200 else None
            last.update(document if isinstance(document, dict) else {"status": f"HTTP {answer.status}"})
            return last.get("status") in ("active", "failed")

        took = ctx.poll(settled, ctx.args.agent_deploy_timeout_seconds, ctx.args.poll_seconds)
        it.highlight("seconds until the deployment settled", took)
        if last.get("status") != "active":
            job = admin.job(created["job_id"])
            it.save_json("deploy-job.json", {"status": job.get("status"), "error": job.get("error"), "events": job.get("events")})
        it.require("agent.deployed", last.get("status") == "active", {"status": last.get("status"), "error": last.get("error")})

        answer = admin.invoke(agent_id, QUESTION, ctx.args.agent_turn_timeout_seconds)
        turn = answer.json() if isinstance(answer.json(), dict) else {}
        it.check("turn.answered", answer.status == 200, {"status": answer.status, "code": answer.code})
        text = str(turn.get("text") or "")
        it.check("turn.is_a_model_answer", ANSWER in text and "[echo" not in text, {"question": QUESTION, "text": text[:300]})
        it.check("turn.opened_a_session", bool(turn.get("session_id")))
        it.highlight("turn latency (ms)", turn.get("latency_ms"))

        if ctx.args.keep_agent:
            it.highlight("left behind", f"agent {name} (--keep-agent)")
            return
        if delete_agent(ctx, it, admin, agent_id, "agent.deleted"):
            ctx.state.set("agent", None)


def delete_agent(ctx: Context, it: Item, admin: Console, agent_id: str, check: str) -> bool:
    """删一个 Agent 并读回它确实没了。删除请求要等 runtime 删完才有应答，所以等得久；一直等不到应答（记 0）
    而读回时已经没了，也算删掉了，耗时记下来。

    等的这两分钟里内置管理员的会话可能失效（别人用它登出一次，它的所有会话都失效）：读回每次都
    先看会话还在不在，不在就重新登录，免得把 401 当成"还没删掉"。"""
    began = ctx.deps.monotonic()
    answered = admin.delete_agent(agent_id)
    if answered == 401:
        answered = ctx.admin().delete_agent(agent_id)
    seen: list[int] = []

    def gone() -> bool:
        answer = ctx.admin().get_agent(agent_id)
        seen.append(answer.status)
        document = answer.json() if isinstance(answer.json(), dict) else {}
        return answer.status == 404 or document.get("status") == "deleted"

    waited = ctx.poll(gone, ctx.args.agent_delete_wait_seconds, ctx.args.poll_seconds)
    it.highlight(f"{check}: seconds from the delete request until the agent was gone", None if waited is None else round(ctx.deps.monotonic() - began, 1))
    return it.check(check, answered in (200, 0) and waited is not None,
                    {"delete": answered or "no answer in time", "gone": waited is not None,
                     **({} if waited is not None else {"last read-back (HTTP status)": seen[-1] if seen else None})})


# ---- 27、29、30 经网关调 COA：接线工具的三步 -----------------------------------------------


def wiring_arguments(ctx: Context) -> list[str]:
    ids, args = ctx.ids, ctx.args
    credentials = ["--profile", args.profile] if args.profile else ["--ambient-credentials"]
    return [
        "--region", ids.region, "--launchpad-env", ids.launchpad_env, "--gateway-name", ids.gateway_name,
        "--target-name", ids.target_name, "--runtime-arn", ids.runtime_arn, "--coa-prefix", ids.coa_prefix,
        "--coa-env", ids.coa_env, "--identity-name", ids.identity_name, "--principal", str(ids.principal),
        # 数据域没有给就不点名：第一步的 precheck 不需要它；点名它的那几步只在给了它的时候才跑（NEED_NAMESPACE）
        *(["--namespace-id", ids.namespace_id] if ids.namespace_id else []), *credentials,
    ]


def _wiring_checks(ctx: Context, it: Item, step: str, extra: list[str], groups: dict[str, str]) -> None:
    """跑接线工具的一步，把它的每一项检查原样记成这一项的检查。"""
    output = it.dir / f"coa-wiring-{step}.json"
    code, report = ctx.deps.wiring([step, *wiring_arguments(ctx), "--execute", *extra, "--output", str(output)])
    it.artifacts.append(output.name)
    for entry in report.get("checks") or []:
        detail = {key: entry.get(key) for key in ("expected", "actual", "detail") if entry.get(key) not in (None, "")}
        it.check(str(entry.get("id")), bool(entry.get("ok")), detail)
    for entry in report.get("skipped") or []:
        it.observe(f"skipped by coa-wiring: {entry.get('id')}", entry.get("reason"))
    if report.get("error"):
        it.check("coa_wiring.ran", False, report["error"])
    it.check("coa_wiring.exit_status", code == 0 and report.get("ok") is True and report.get("mode") == "execute",
             {"exit": code, "ok": report.get("ok"), "mode": report.get("mode")})
    checks = report.get("checks") or []
    for label, prefix in groups.items():
        mine = [entry for entry in checks if str(entry.get("id", "")).startswith(prefix)]
        it.highlight(label, f"{sum(1 for entry in mine if entry.get('ok'))} of {len(mine)} checks pass")


def _wiring_item(ctx: Context, number: int, step: str, extra: list[str], groups: dict[str, str]) -> None:
    with ctx.item(number) as it:
        _wiring_checks(ctx, it, step, extra, groups)


def coa_tools(ctx: Context) -> None:
    """前一半：六个工具带数据的调用，以一个有授权的合成账号的身份发（接线工具登录控制台，由控制台带上它的令牌），
    外加不带令牌的调用必须被拒；后一半看带着用户时 COA 按谁做的、记的是谁。

    专用服务只按一次调用所替的那个人读数据（没有服务身份后备）。统一登录还没有接通时（``--without-end-user-identity``）
    没有人读得到数据：这一项只做“不带令牌的调用被拒”，记 not-run。
    """
    with ctx.item(COA_TOOLS) as it:
        if not ctx.end_user_identity(it):
            _wiring_checks(ctx, it, "smoke-ungranted", [], {"a call without a user token": "ungranted."})
            return
        login, parameter = ctx.args.data_user_login, ctx.args.data_user_password_parameter
        it.require("data_user.given", bool(login and parameter),
                   {"hint": "--data-user-login and --data-user-password-parameter: an account at the identity provider that holds a grant "
                            "in the data domain; COA's service runtime reads data only as the person a call is made for"})
        extra = ["--fixture", ctx.args.fixture, "--unpinned-namespace-id", ctx.args.unpinned_namespace_id, *as_data_user(ctx)]
        _wiring_checks(ctx, it, "smoke-granted", extra, {
            "the six tools": "ok.", "calls that must be refused": "refused.", "a call without a user token": "without_user."})
        identity.end_user(ctx, it)


def as_data_user(ctx: Context) -> list[str]:
    """接线工具“以测试账户登录控制台”的那六项；这一轮没有这个账户（没给，或统一登录还没接通）时是空的。"""
    login, parameter = ctx.args.data_user_login, ctx.args.data_user_password_parameter
    if ctx.no_end_user or not (login and parameter):
        return []
    return ["--console-url", ctx.console_url, "--console-ca-file", ctx.args.ca_file, "--console-workspace", ctx.args.console_workspace,
            "--idp-issuer", ctx.issuer, "--user-login", login, "--user-password-parameter", parameter]


#: 开关和限额两项：网关上挂着拦截器而这一轮没有测试账户时，接线工具拒绝运行；这里补一句该给驱动什么。
BEHIND_NEEDS_THE_DATA_USER = ("behind the gateway interceptor a call without a person's token never reaches COA, so this item sends its calls "
                              "as a test account through the console: give --data-user-login and --data-user-password-parameter "
                              "(an account that holds a grant in the data domain), with the end user's identity connected")


def _exclusive_item(ctx: Context, number: int, step: str, extra: list[str]) -> None:
    """29、30：接线工具的一步。没挂拦截器的网关上它的调用不带用户令牌；挂着时以测试账户本人经控制台发（给得出就给）。"""
    with ctx.item(number) as it:
        person = as_data_user(ctx)
        if not person:
            it.observe("no test account for this round", BEHIND_NEEDS_THE_DATA_USER)
        _wiring_checks(ctx, it, step, [*extra, *person], {})


def killswitch(ctx: Context) -> None:
    _exclusive_item(ctx, KILLSWITCH, "check-killswitch", [])


def limits(ctx: Context) -> None:
    _exclusive_item(ctx, LIMITS, "check-limits", [
        "--expect-calls-per-minute", str(ctx.args.expect_calls_per_minute),
        "--expect-calls-per-day", str(ctx.args.expect_calls_per_day),
        *(["--include-daily"] if ctx.args.include_daily else []),
    ])


# ---- 28 并入控制台的数据页面 ---------------------------------------------------------------


def answers(response: Any) -> bool:
    """这是 COA 对"读自己的授权"的回答：200，而且是带授权列表的 JSON。只看 200 不够：没有转发的时候，
    控制台会拿单页应用的入口文档作答，那也是 200。"""
    document = response.json()
    return response.status == 200 and isinstance(document, dict) and isinstance(document.get("grants"), list)


def outcome(response: Any) -> dict[str, Any]:
    """一次数据请求的结果里能进证据的两样。"""
    return {"status": response.status, "code": response.code}


def data_pages(ctx: Context) -> None:
    namespace = str(ctx.ids.namespace_id)
    with ctx.item(DATA_PAGES) as it:
        user, password, _email = ctx.first_admin()
        session = ctx.new_console()
        signed = session.sso_sign_in(idp.Account(user, password), ctx.issuer)
        it.require("console.signed_in", signed.kind == "console",
                   {**signed.brief(), "hint": f"the first administrator needs an approved console account: item {FIRST_ADMIN}"})

        page = session.page("/namespaces")
        it.check(
            "page.the_console_serves_the_data_page_address",
            page.status == 200 and "text/html" in (page.header("Content-Type") or "") and 'id="root"' in page.text,
            {"status": page.status, "content_type": page.header("Content-Type")},
        )
        answer = session.runtime_config()
        config = answer.json()
        it.require("runtime_config.served_at_the_console_address", answer.status == 200 and isinstance(config, dict),
                   {"status": answer.status, "content_type": answer.header("Content-Type")})
        assert isinstance(config, dict)
        api = str(config.get("apiEndpoint") or "")
        # 请求要去的地址只能是本地址上的路径：浏览器带着会话去别处，会话就给了别处
        it.require("runtime_config.api_is_a_path_on_the_console_address", api.startswith("/") and not api.startswith("//"), {"apiEndpoint": api})
        it.check("runtime_config.names_the_issuer", str(config.get("authority") or "").rstrip("/") == ctx.issuer,
                 {"authority": config.get("authority")})

        # 页面取数据的三次读：只带控制台的会话，令牌由控制台后端加到转发的请求上
        listed = session.data_api(api, "/namespaces")
        body = listed.json() if isinstance(listed.json(), dict) else {}
        found = [entry.get("namespaceId") for entry in body.get("namespaces") or [] if isinstance(entry, dict)]
        it.check("data.namespaces_listed", listed.status == 200 and namespace in found,
                 {"status": listed.status, "code": listed.code, "count": len(found), "has_the_namespace": namespace in found})
        one = session.data_api(api, f"/namespaces/{namespace}")
        detail = one.json() if isinstance(one.json(), dict) else {}
        it.check("data.namespace_read", one.status == 200 and (detail.get("namespace") or {}).get("namespaceId") == namespace,
                 {"status": one.status, "status_of_the_namespace": (detail.get("namespace") or {}).get("status")})
        sources = session.data_api(api, f"/namespaces/{namespace}/sources")
        document = sources.json() if isinstance(sources.json(), dict) else {}
        rows = next((value for value in document.values() if isinstance(value, list)), [])
        it.check("data.sources_listed", sources.status == 200 and len(rows) >= 1, {"status": sources.status, "count": len(rows)})

        # 谁拿不到：没有控制台会话的人（带不带别处来的令牌都一样）、内置管理员、不是从控制台页面发出的请求
        bare = session.data_api(api, "/namespaces", cookies=False)
        it.check("refused.without_a_console_session", (bare.status, bare.code) == (401, SIGN_IN_FIRST), outcome(bare))
        claimed = {"Authorization": "Bearer not-a-token"}
        forged = session.data_api(api, "/namespaces", headers=claimed, cookies=False)
        overridden = session.data_api(api, "/namespaces", headers=claimed)
        it.check("refused.a_token_from_the_browser_decides_nothing", (forged.status, overridden.status) == (401, 200),
                 {"without a session": forged.status, "with the session and a made-up token": overridden.status})
        builtin = ctx.admin().data_api(api, "/namespaces")
        it.check("refused.the_builtin_administrator_has_no_identity_there", (builtin.status, builtin.code) == (403, NO_IDENTITY), outcome(builtin))
        written = session.data_api(api, "/namespaces", marked=False, method="POST")
        it.check("refused.a_write_without_the_consoles_marker", (written.status, written.code) == (403, CROSS_SITE), outcome(written))
        elsewhere = session.data_api(api, "/namespaces", headers={"Sec-Fetch-Site": "cross-site"})
        other_origin = session.data_api(api, "/namespaces", headers={"Origin": "https://elsewhere.example"})
        it.check("refused.a_request_from_another_site", {(r.status, r.code) for r in (elsewhere, other_origin)} == {(403, CROSS_SITE)},
                 {"Sec-Fetch-Site: cross-site": outcome(elsewhere), "Origin of another site": outcome(other_origin)})
        direct = session.agent.request("GET", ctx.console_url + DIRECT_COA_PREFIX + "/namespaces", headers={"Accept": "application/json"})
        it.check("refused.the_direct_coa_prefix_answers_404", direct.status == 404, {"status": direct.status})

        # 令牌到不了浏览器：问后端要令牌的那个地址对外不存在，上面每个应答里都没有令牌
        asked = session.call("GET", DATA_AUTHORIZE_PATH, headers={"X-Launchpad-Subrequest": "data-pages"})
        seen = [answer, listed, one, sources, bare, forged, overridden, builtin, written, elsewhere, other_origin, direct, asked]
        leaked = [index for index, response in enumerate(seen) if _JWT.search(response.text + json.dumps(response.headers)) or response.header("X-Coa-Authorization")]
        it.check("token.none_reaches_the_client", asked.status == 404 and not leaked,
                 {"the address the host asks the back end at, from outside": asked.status, "answers searched": len(seen), "answers with a token": leaked})
        it.observe("the client the MCP page shows (display only; no browser signs in with it)", config.get("clientId"))
        it.highlight("not covered here", "rendering in a browser, streaming answers and downloads (launchpad/tests/e2e/oidc-local, and the manual walk of 09 gate 5); "
                     f"pending, disabled, expired and signed-out accounts are items {NEW_USER}, {DISABLE}, {EXPIRY} and {SIGN_OUT}")
        it.save_json("runtime-config.json", {key: config.get(key) for key in ("region", "authority", "clientId", "apiEndpoint", "version")})


# ---- 31 备份能不能恢复到最近的时间点（只读） -----------------------------------------------


def backups_restorable(ctx: Context) -> None:
    with ctx.item(BACKUPS) as it:
        now = ctx.deps.now()
        stores = backups.data_stores(ctx.deps.aws("cloudformation"), ctx.ids.coa_prefix, ctx.ids.coa_env)
        exempt = set(ctx.args.backup_exempt or [])
        found = {kind: [name for _, k, name in stores if k == kind] for kind in backups.KINDS}
        it.check("data_stores.every_kind_found", all(found.values()), {backups.KINDS[kind]: len(names) for kind, names in found.items()})
        not_restorable: dict[str, str] = {}
        for stack, kind, name in stores:
            if name in exempt:
                continue
            problem, said = backups.problem_of(ctx.deps.aws, kind, name, now)
            if problem:
                not_restorable[f"{stack}: {backups.KINDS[kind]} {name}"] = f"{problem} ({said})"
        it.check("data_stores.restorable_to_a_recent_point", not not_restorable,
                 {"read": len(stores) - len(exempt & {name for _, _, name in stores}), "not restorable": not_restorable})
        unknown = sorted(exempt - {name for _, _, name in stores})
        it.check("exemptions.name_existing_stores", not unknown, {"exempt but not in the deployment": unknown})
        it.highlight("exempt on purpose (--backup-exempt)", sorted(exempt) or "none")
        it.highlight("not covered here", "a restore drill into a database; the console host's ledger, which has no backup: "
                     "a lost or broken one is answered by deploying the console again from code")


# ---- 一轮结束后的清理 ----------------------------------------------------------------------


def teardown(ctx: Context) -> list[str]:
    """删掉这一轮自己建的：成员在控制台的账号和访问凭证、它们在身份源的账号、没删掉的 Agent。返回做了什么。"""
    done: list[str] = []
    admin = ctx.admin()
    # 凭证随账号一起没：下面删账号时控制台会作废它名下的全部凭证。这里先按编号作废一遍，是为了账号删不掉时凭证也不留下
    for credential in list(ctx.state.get("api_credentials") or []):
        if credential.get("id"):
            done.append(f"access credential {credential.get('name')}: HTTP {admin.revoke_credential(str(credential['id']))}")
    ctx.state.set("api_credentials", None)
    members = list(ctx.state.get("members") or [])
    if ctx.state.get("member") and ctx.member_email not in members:
        members.append(ctx.member_email)
    for email in members:
        # 先身份源、后控制台（见 new_user 里的说明）：反过来，控制台拒绝删管理函数开的账号，这一轮的账号就留下了
        answer = ctx.directory.delete_user(email)
        done.append(f"identity provider account {email}: {json.dumps(answer, ensure_ascii=False)[:120]}")
        row = admin.find_user(email)
        if row is not None:
            admin.delete_user(row["id"])
            done.append(f"console account {email}: deleted")
        ctx.state.set("members", [m for m in ctx.state.get("members") or [] if m != email])
    ctx.state.set("members", None)
    ctx.state.set("member", None)
    # 这一轮在申请页上申请的账号：还在等的经控制台拒绝（就是删掉）；批准过的是个普通账号，两边都删。
    # 名字是提交之前记下的，所以删之前再认一遍：身份源里叫这个名字的账号要么没有邮箱（一条申请），要么是批准时给的
    # 占位地址。带着别的邮箱的是别人开的真账号（申请当时就因重名没被接受）：不删，留在名单里报出来。
    kept_applicants = []
    for login in list(ctx.state.get("applicants") or []):
        found = ctx.directory.get_account(login)
        if found.get("exists") is True and found.get("email") not in (None, "", ctx.placeholder_email(login)):
            done.append(f"identity provider account {login}: NOT deleted, it carries an address this run did not give it")
            kept_applicants.append(login)
            continue
        waiting = admin.application_of(login) if admin.applications().status == 200 else None
        if waiting is not None:
            done.append(f"application {login}: rejected, HTTP {admin.reject_application(str(waiting['id'])).status}")
        answer = ctx.directory.delete_account(login)
        done.append(f"identity provider account {login}: {json.dumps(answer, ensure_ascii=False)[:120]}")
        row = admin.find_user(ctx.placeholder_email(login))
        if row is not None:
            admin.delete_user(row["id"])
            done.append(f"console account of {login}: deleted")
    ctx.state.set("applicants", kept_applicants or None)
    agents = list(ctx.state.get("agents") or []) + ([ctx.state.get("agent")] if ctx.state.get("agent") else [])
    if not ctx.args.keep_agent:
        for left in agents:
            done.append(f"agent {left.get('name')}: HTTP {admin.delete_agent(str(left['id']))}")
        ctx.state.set("agents", None)
        ctx.state.set("agent", None)
    return done


def left_behind(ctx: Context) -> dict[str, str]:
    """这一轮留下的东西（汇总里的 ``left_behind``）：名字 → 怎么处理。"""
    kept = "kept; deleted by --run-id … --teardown --execute"
    out: dict[str, str] = {}
    members = list(ctx.state.get("members") or [])
    if ctx.state.get("member") and ctx.member_email not in members:
        members.append(ctx.member_email)
    for email in members:
        out[f"user {email} (identity provider and console)"] = kept
    for login in list(ctx.state.get("applicants") or []):
        out[f"account {login} applied for on the provider's page (identity provider; console once approved)"] = kept
    for credential in list(ctx.state.get("api_credentials") or []):
        out[f"/v1 access credential {credential.get('name')}"] = kept
    for left in list(ctx.state.get("agents") or []) + ([ctx.state.get("agent")] if ctx.state.get("agent") else []):
        out[f"agent {left.get('name')}"] = "kept (--keep-agent)" if ctx.args.keep_agent else kept
    if ctx.state.get("provider_registered_by_this_run"):
        name = ctx.state.get("provider_registered_by_this_run")
        out[f"model provider {name} and its model"] = "kept on purpose: they are the environment's own"
    return out


RUNNERS: dict[int, Callable[[Context], None]] = {
    BUILTIN_ADMIN: builtin_admin, FIRST_ADMIN: first_admin, NEW_USER: new_user, DISABLE: disable, MODEL: model_provider,
    AGENT: agent, COA_TOOLS: coa_tools, DATA_PAGES: data_pages, KILLSWITCH: killswitch, LIMITS: limits, BACKUPS: backups_restorable,
}


def run(ctx: Context, number: int) -> None:
    """跑一项。它整项依赖的东西还没有（分阶段验收）时不执行，记 not-run 和理由。"""
    reason = ctx.not_ready_for(number)
    if reason is None:
        RUNNERS[number](ctx)
        return
    with ctx.item(number):
        skip(reason)


def _more() -> None:
    """32 到 43 项在另外两个文件里；它们用这里的 ``Context``，所以等这个文件的名字都有了再引入。"""
    from . import items_more, items_sso  # noqa: PLC0415

    RUNNERS.update({
        SIGN_OUT: items_sso.sign_out, EXPIRY: items_sso.expiry, TOKEN_MIXING: items_sso.token_mixing, IDP_SURFACE: items_sso.idp_surface,
        CONCURRENT: items_sso.concurrent_sign_ins, MEMBERS: items_more.members, NO_GRANT: items_more.no_grant,
        PROTECTION: items_more.protection, HOST_SURFACE: items_more.host_surface, PLATFORM: items_more.platform,
        SERVICE_TOKEN: items_more.service_token, AGENT_QUESTIONS: items_more.agent_questions,
    })


def plan_of(number: int, ctx_names: dict[str, str]) -> dict[str, Any]:
    """演练模式打印的：这一项会发哪些调用、会改什么。纯函数，什么都不调。"""
    n = ctx_names
    console, issuer, init = n["console"], n["issuer"], n["init"]
    sso = [f"GET {console}/api/auth/oidc/login", f"GET/POST {issuer}/… (sign-in form)", f"GET {console}/api/auth/oidc/callback"]
    wiring = "coa-wiring {} --execute (integration/README.md)"
    behind = (f"behind the gateway interceptor the step's calls are POST {console}/api/tools/call as --data-user-login "
              "(signed in at the identity provider), not unsigned-in calls straight to the gateway")
    plans: dict[int, dict[str, Any]] = {
        BUILTIN_ADMIN: {
            "calls": [f"ssm:GetParameter {n['password_parameter']} (with decryption)", f"POST {console}/api/auth/login (one wrong password, then the right one)",
                      f"GET {console}/api/auth/status", f"GET {console}/api/users", f"POST {console}/api/auth/logout"],
            "changes": ["ends every session of the built-in administrator (its sign-out does)", "one failed sign-in in the console's per-source window"],
        },
        FIRST_ADMIN: {
            "calls": [f"secretsmanager:GetSecretValue {n['initial_admin_secret']}", *sso, f"GET/PATCH {console}/api/users (approve, when the account is new)"],
            "changes": ["with --first-admin-login: the first administrator's password becomes E2E_ADMIN_PASSWORD",
                        "a console account for the first administrator, approved, when it has none yet",
                        "one refused sign-in with the temporary password at the identity provider"],
        },
        NEW_USER: {
            "calls": [f"lambda:Invoke {init} (add-user, resetPassword)", f"secretsmanager:GetSecretValue {n['user_secret_prefix']}{n['member'].split('@', 1)[0]}",
                      *sso, f"GET/PATCH/DELETE {console}/api/users", f"POST {console}/api/auth/login (the member's address: must be refused)",
                      f"GET {console}<apiEndpoint>/principals/me/grants (the console session only)"],
            "changes": [f"identity provider account {n['member']} (created or its temporary password reissued), its password replaced",
                        f"console account {n['member']}: an earlier one deleted, a new one created by the sign-in and approved"],
        },
        DISABLE: {
            "calls": [f"lambda:Invoke {init} (add-user, enable-user after an earlier run, disable-user, get-user)", *sso, f"POST {console}/v1/auth/pairings, POST {console}/api/auth/pairings/{{code}}/approve (and the password again at the identity provider), POST {console}/v1/auth/pairings/token", f"GET {console}/v1/agents (with the access credential)",
                      f"GET {console}/api/agents (polled until refused)", f"GET {console}<apiEndpoint>/principals/me/grants (the console session only)"],
            "changes": [f"identity provider account {n['member']}: DISABLED and its sessions ended", f"console account {n['member']}: disabled by the console itself",
                        f"/v1 access credential {n['key']}: paired, then refused"],
        },
        MODEL: {
            "calls": [f"GET {console}/api/settings/model-providers", f"POST …/model-providers (only when {n['provider']} is not registered)",
                      "ssm:DescribeParameters (the key parameter's version; its value is never read)",
                      "POST …/{id}/credential (when not configured, or registered from an older version of the parameter)", "POST …/{id}/probe", "POST …/{id}/models (only when the model is not there)",
                      "POST …/{id}/models/{model}/probe"],
            "changes": [f"model provider {n['provider']} and model {n['model']}: registered when missing (they stay)", "a few model requests (the probes)"],
        },
        AGENT: {
            "calls": [f"POST {console}/api/agents", f"GET {console}/api/agents/{{id}} (polled)", f"POST {console}/api/agents/{{id}}/invoke", f"DELETE {console}/api/agents/{{id}}"],
            "changes": [f"agent {n['agent']}: created, deployed (a build and a runtime), one turn, deleted unless --keep-agent"],
        },
        COA_TOOLS: {
            "calls": [wiring.format("smoke-granted"), *sso, f"lambda:Invoke {init} (add-user, get-user)",
                      "bedrock-agentcore-control:ListGateways, GetGateway (is the interceptor attached: who refuses a call that names nobody)",
                      f"POST {console}/api/tools/call × 3 (the first administrator, a member without a COA grant, the built-in administrator)",
                      f"logs:FilterLogEvents {n['service_log_group']} (COA's audit lines of the three calls)"],
            "changes": [f"account {n['member'].replace('@', '-a@')}", "14 or more tool calls counted against the service identity"],
        },
        DATA_PAGES: {
            "calls": [*sso, f"GET {console}/namespaces", f"GET {console}/runtime-config.json",
                      f"GET {console}<apiEndpoint>/namespaces, /namespaces/{n['namespace']}, /namespaces/{n['namespace']}/sources "
                      "(the console session only; no token is asked for anywhere)",
                      f"GET {console}<apiEndpoint>/namespaces without a session, with a made-up token, as the built-in administrator, as another site would send it",
                      f"POST {console}<apiEndpoint>/namespaces without the console's marker header (must be refused before it is forwarded)",
                      f"GET {console}{DIRECT_COA_PREFIX}/namespaces and {console}{DATA_AUTHORIZE_PATH} (both must be 404)"],
            "changes": ["none"],
        },
        KILLSWITCH: {"calls": [wiring.format("check-killswitch"), behind],
                     "changes": ["EXCLUSIVE: the service identity is disabled, then enabled again; every COA tool call through the gateway is refused in between"]},
        BACKUPS: {
            "calls": [f"cloudformation:DescribeStacks, ListStackResources ({n['deployment']}-*)", "dynamodb:DescribeContinuousBackups (every table)",
                      "rds:DescribeDBInstances, neptune:DescribeDBClusters (the identity database, the graph cluster)"],
            "changes": ["none"],
        },
        SIGN_OUT: {
            "calls": [f"lambda:Invoke {init} (add-user)", *sso, f"POST {console}/api/auth/logout", f"GET {issuer}/protocol/openid-connect/logout",
                      f"GET/POST {issuer}/protocol/openid-connect/logout (the provider's own sign-out page, confirmed)", f"GET {console}<apiEndpoint>/principals/me/grants (the console session only)"],
            "changes": [f"identity provider and console account {n['member'].replace('@', '-out@')}; its sessions are ended twice"],
        },
        EXPIRY: {
            "calls": [f"lambda:Invoke {init} (add-user)", *sso, f"PATCH {console}/api/users/{{id}} (expires_at in the past, then 7 more days)",
                      f"GET {console}<apiEndpoint>/principals/me/grants (the console session only)"],
            "changes": [f"identity provider and console account {n['member'].replace('@', '-exp@')}: expired for the length of the item, then valid again"],
        },
        TOKEN_MIXING: {
            "calls": [f"lambda:Invoke {init} (add-user)", *sso, f"a pairing as in item 24", f"GET {console}/api/agents, /v1/agents, <apiEndpoint>/principals/me/grants with the wrong credential each",
                      f"GET {issuer.split('/idp/')[0]}/api/principals/me/grants (COA's entry, directly: must be refused)"],
            "changes": [f"identity provider and console account {n['member'].replace('@', '-mix@')}; one /v1 access credential, revoked"],
        },
        IDP_SURFACE: {
            "calls": [f"GET {issuer.split('/idp/')[0]}/idp/admin/ and the master realm (must be 404)", f"GET {issuer}/.well-known/openid-configuration",
                      f"GET {issuer}/protocol/openid-connect/registrations",
                      f"lambda:Invoke {init} (add-user)", f"{n['lockout']} sign-ins with a wrong password, then one with the right one",
                      "ONLY while the provider takes applications: " + "; ".join([
                          f"GET {console}/api/auth/oidc/apply and two submissions of the provider's application form",
                          f"GET {console}/api/users/applications, POST …/{{id}}/approve (one), POST …/{{id}}/reject (the other)",
                          "sign-ins and token requests as the applicant that must all be refused",
                          f"lambda:Invoke {init.removesuffix('-idp-init')}-idp-applications (sweep-applications: what its schedule runs)",
                          f"lambda:Invoke {init} (get-user)"])],
            "changes": [f"identity provider account {n['member'].replace('@', '-lock@')}: LOCKED by the wrong passwords (deleted by the teardown)",
                        "ONLY while the provider takes applications: two accounts applied for on the provider's page, "
                        f"{n['member'].split('@')[0]}-ap1 (approved: a console account too; both deleted by the teardown) and "
                        f"{n['member'].split('@')[0]}-ap2 (rejected, which deletes it); one sweep of applications past the deployment's time limit "
                        "(it deletes those, as the schedule does every 15 minutes, and nothing else)"],
        },
        CONCURRENT: {
            "calls": [f"lambda:Invoke {init} (add-user) × {n['concurrent']}", f"{n['concurrent']} sign-ins at once: " + ", ".join(sso)],
            "changes": [f"{n['concurrent']} identity provider accounts {n['member'].replace('@', '-cNN@')} and as many pending console accounts"],
        },
        MEMBERS: {
            "calls": [f"lambda:Invoke {init} (add-user) × 2", *sso, f"a pairing as in item 24; GET/DELETE {console}/api/auth/api-credentials", f"GET/PATCH/DELETE {console}/api/users (as a member: must be 403)",
                      f"PATCH {console}/api/users/{{id}} (workspace grant taken away, then given back)", f"GET {console}/api/users (the whole table)"],
            "changes": [f"accounts {n['member'].replace('@', '-a@')} and {n['member'].replace('@', '-b@')}; one /v1 access credential, revoked; one workspace grant revoked for a moment"],
        },
        NO_GRANT: {
            "calls": [f"lambda:Invoke {init} (add-user)", *sso, f"GET {console}<apiEndpoint>/principals/me/grants, /namespaces, /grants, /roles, /system-health (the console session only)",
                      f"PATCH {console}/api/users/{{id}} (role admin, then member again)"],
            "changes": [f"account {n['member'].replace('@', '-a@')}: a console administrator for the length of the item"],
        },
        PROTECTION: {
            "calls": [f"cloudformation:DescribeStacks ({n['deployment']}-<the eight stacks with data>, {n['host_stack']})", f"cloudformation:ListStackResources ({n['host_stack']})",
                      "ec2:DescribeInstances, DescribeInstanceAttribute, DescribeAddresses", "logs:DescribeLogGroups",
                      f"cloudformation:GetTemplate ({n['deployment']}-identity)"],
            "changes": ["none"],
        },
        HOST_SURFACE: {
            "calls": [f"cloudformation:ListStackResources ({n['host_stack']})", "ec2:DescribeInstances, DescribeSecurityGroups", "iam:GetInstanceProfile, ListAttachedRolePolicies"],
            "changes": ["none"],
        },
        PLATFORM: {
            "calls": [f"POST {console}/api/agents (with the {n['target']} tools and short-term memory)", f"lambda:Invoke {init} (add-user) × 2", *sso,
                      f"POST {console}/api/agents/{{id}}/invoke × 3", f"GET {console}/api/traces/{{session}} (polled)", f"GET {console}/api/chat/{{id}}/sessions, /history",
                      f"DELETE {console}/api/agents/{{id}}"],
            "changes": [f"agent {n['agent']}-tool: created, deployed (a build and a runtime), three turns, deleted unless --keep-agent; the tool calls of the first turn "
                        "counted against the service identity"],
        },
        SERVICE_TOKEN: {
            "calls": [f"secretsmanager:GetSecretValue {n['deployment']}-idp/service/{n['identity']}", "POST <its tokenEndpoint> (client credentials)"],
            "changes": ["none; one service token, read for its claims and dropped"],
        },
        AGENT_QUESTIONS: {
            "calls": [f"POST {console}/api/agents × 2 (launchpad and deepseek harness, with the {n['target']} tools)", f"POST {console}/api/agents/{{id}}/invoke for every question",
                      f"DELETE {console}/api/agents/{{id}} × 2"],
            "changes": [f"agents {n['agent']}-ql and {n['agent']}-qd: created, deployed (two builds), asked, deleted unless --keep-agent; tool calls counted against the service identity"],
        },
        LIMITS: {"calls": [wiring.format("check-limits"), behind],
                 "changes": ["EXCLUSIVE: the per-minute limit is lowered for about a minute, then restored; other callers are throttled in between"]},
    }
    return {"step": f"item {number}: {TITLES[number]}", "item": number, **plans[number]}


_more()
