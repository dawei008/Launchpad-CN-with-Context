"""验收驱动的假环境：一个假的控制台、一个假的入口（身份源的登录页和 COA 的接口）、假的 AWS。不访问网络。

``Env`` 把三样接在一起，网关和 COA 专用服务那一半就是接线工具的假环境（``wiring_fakes.World``）。
行为照两边的文档建模：

- 身份源（``coa/docs/cn/interfaces/idp.md``）：授权码加 PKCE；登录表单的字段是 ``username``、``password``；
  临时密码登录后先出换密码的表单（``password-new``、``password-confirm``），不发授权码；停用的账号登不上、
  它的会话全部结束，并通知登记了登出地址的应用。
- 控制台（``launchpad/docs/cn/interfaces/users-and-ownership.md`` §9）：第一次登录建一个待批准的成员，没有会话；
  管理员批准之后才能进；会话 Cookie 在 ``/api`` 下；收到登出通知或每 15 分钟去问身份源，停用的账号连同它的密钥一起停；
  内置管理员登出一次，它的所有会话都失效。

每个"开关"（``Console`` 和 ``Idp`` 上的布尔值）对应一种产品缺陷，测试把它关掉，看驱动的哪一项变红。
标识全是编的。
"""

from __future__ import annotations

import base64
import hashlib
import io
import itertools
import json
import pathlib
import sys
import urllib.parse
from typing import Any

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "acceptance"))

import product_source
import wiring_fakes
from wiring_fakes import GATEWAY_ID, NAMESPACE, OTHER_NAMESPACE, PRINCIPAL, RUNTIME_ARN, WORKSPACE

from coa_wiring import cli as wiring_cli
from lpcoa_acceptance import cli, items
from lpcoa_acceptance.http import HttpError

CONSOLE = "https://203.0.113.20:8443"  # 文档用的地址段；部署里两个地址也是 IP
ENTRY = "https://203.0.113.10:8443"
REALM = "platform"
ISSUER = f"{ENTRY}/idp/realms/{REALM}"
REALM_PATH = f"/idp/realms/{REALM}"
PARAMETER = "launchpad-console-password-v3"
CONSOLE_PASSWORD = wiring_fakes.PASSWORD
#: 控制台内置应急管理员的登录名：测试里只有这一处写它。
BUILTIN_ADMIN = "local-admin"  # 控制台内置管理员只有这一个名字（admin 是身份源里的第一个管理员）
#: 身份源里第一个管理员的登录名（另一个人，碰巧也叫这个名字）。
FIRST_ADMIN = "admin"
FIRST_ADMIN_EMAIL = f"admin@{REALM}.invalid"
CHOSEN_PASSWORD = "Chosen-by-the-run-0001"  # noqa: S105 - 假的
INIT_FUNCTION = "coa3-v3-idp-init"
APPLICATIONS_FUNCTION = "coa3-v3-idp-applications"  # 控制台主机能调的窄函数：申请的列出、通过、拒绝，和定时的那次检查
#: 申请提交之后、和没被批准的账号输对密码之后，身份源说的话（真的 Keycloak 对接受 JSON 的客户端答 401 的 JSON）
APPLIED = "申请已提交。管理员批准之后，请回到控制台，用刚才的登录名和密码登录；在此之前这个账户不能登录。"
WAITING = "这个账户还在等待管理员批准。"
SECRET_PREFIX = "coa3-v3-idp/"
PROVIDER = "litellm"
MODEL = "glm-test"
MODEL_URL = "https://models.example.internal/v1"
HOST_STACK = "launchpad-cn-ec2-v3"
SERVICE_SECRET = "coa3-v3-idp/service/launchpad"
QUESTIONS = {"questions": [{"question": "What is Net Revenue?", "contains": ["188000"]}, {"question": "Which metrics exist?", "contains": ["Net_Revenue"]}]}

FIXTURE = {
    "calls": {
        "list_metrics": {"arguments": {}, "contains": ["Net_Revenue"]},
        "query": {"arguments": {"query": "What is Net Revenue?"}, "contains": ["188000"]},
        "describe_schema": {"arguments": {}, "contains": ["customers"]},
        "rag_retrieval": {"arguments": {"query": "late delivery incident"}},
        "translate_sparql": {"arguments": {"query": "How many orders are there?"}, "contains": ["SELECT"]},
        "graph_traversal": {"arguments": {"startUri": "http://coa.example/namespace/{namespace_id}/ontology#Customers"}},
    },
}

_ids = itertools.count(1)


def _next(prefix: str) -> str:
    return f"{prefix}{next(_ids):04d}"


def _chosen_namespace(text: str) -> str | None:
    """数据工具回的是可选的数据域清单时，模型会选的那一个：对上名字的，或者清单里唯一的一个。"""
    try:
        answer = json.loads(text)
    except ValueError:
        return None
    if not isinstance(answer, dict) or answer.get("namespaceRequired") is not True:
        return None
    domains = answer.get("dataDomains") or []
    return answer.get("matchedNamespaceId") or (domains[0]["namespaceId"] if len(domains) == 1 else None)


def _json(status: int, document: Any, headers: list[tuple[str, str]] | None = None) -> tuple[int, list[tuple[str, str]], str]:
    return status, [("Content-Type", "application/json"), *(headers or [])], json.dumps(document)


def _html(status: int, body: str, headers: list[tuple[str, str]] | None = None) -> tuple[int, list[tuple[str, str]], str]:
    return status, [("Content-Type", "text/html; charset=utf-8"), *(headers or [])], body


def _redirect(location: str, headers: list[tuple[str, str]] | None = None) -> tuple[int, list[tuple[str, str]], str]:
    return 302, [("Location", location), *(headers or [])], ""


def _token_shaped() -> str:
    part = base64.urlsafe_b64encode(json.dumps({"alg": "RS256", "sub": "somebody"}).encode()).decode().rstrip("=")
    return f"{part}.{part}.signature"


def _cookies(headers: dict[str, str]) -> dict[str, str]:
    out = {}
    for part in headers.get("Cookie", "").split(";"):
        name, _, value = part.strip().partition("=")
        if name:
            out[name] = value
    return out


def _b64(document: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(document).encode()).rstrip(b"=").decode()


# ---- 身份源 --------------------------------------------------------------------------------


class Idp:
    """假的 Keycloak：realm 的登录页、令牌端点，和管理函数的用户动作。"""

    def __init__(self, env: Env) -> None:
        self.env = env
        self.users: dict[str, dict[str, Any]] = {}
        self.secrets: dict[str, str] = {}
        self.sessions: dict[str, str] = {}  # 身份 Cookie → 邮箱
        self.pending: dict[str, dict[str, Any]] = {}  # 登录事务
        self.codes: dict[str, dict[str, Any]] = {}
        self.tokens: dict[str, str] = {}  # 发出的 ID 令牌 → 邮箱
        self.clients: dict[str, dict[str, Any]] = {
            # 浏览器用的客户端只有这一个：数据页面没有自己的客户端（令牌由控制台后端代持）
            "launchpad-web": {"redirects": [f"{CONSOLE}/api/auth/oidc/callback"], "origins": []},
            # 控制台之外让人登录的两处：自己装的 MCP 客户端、账号自助页
            "coa-mcp-cli": {"redirects": ["http://localhost:9876/oauth/callback"], "origins": []},
            "account-console": {"redirects": [f"{ISSUER}/account/"], "origins": []},
        }
        self.failed_sign_ins = 0
        # 开关：产品缺陷
        self.temporary_password_forces_change = True
        self.disable_ends_sessions = True
        self.notifies_console = True  # 停用时发登出通知
        self.get_user_gives_the_id = True  # 管理函数的 get-user 答不答身份源给这个账号的 id
        self.old_password_dies = True  # 换了密码之后，原来的（临时）密码不再能登录
        self.reported_issuer = ISSUER  # 发现文档里报的签发者
        self.replaced: dict[str, str] = {}  # 邮箱 → 被换掉的那个密码
        self.refresh: dict[str, str] = {}  # 刷新令牌 → 邮箱
        self.failures: dict[str, int] = {}  # 邮箱 → 连续输错的次数
        self.lockout_after = 30
        self.brute_force_protected = True
        self.accepts_any_password = False  # 缺陷
        # 申请账户（coa/docs/cn/interfaces/idp.md §8a）。申请页开着：发现文档列出 prompt=create，登录页有"申请账户"，
        # 提交建出一个等批准的账号（没有邮箱、不在任何组、没有 approved 标记）
        self.registration_open = False
        # 开关：产品缺陷
        self.link_without_the_page = False  # 申请页关着，登录页上却还有注册链接
        self.form_without_the_page = False  # 申请页关着，注册地址却照样给表单（自助注册）
        self.link_hidden = False  # 申请页开着，登录页上却没有入口
        self.registering_signs_in = False  # 提交申请就带着授权码回了应用
        self.applications_carry_an_address = False  # 申请建出的账号带着申请人填的邮箱
        self.gate_holds = True  # False：没被批准的账号输对密码就登录了
        self.password_grant_clients: set[str] = set()  # 这些客户端收直接递来的密码
        self.reject_deletes = True
        self.approve_lets_in = True
        # 定时的那次检查不该删任何账号。产品缺陷：它删了——"applications past fourteen days"：等了十四天以上的申请
        # （从前的做法）；"every application"：所有申请；"accounts nobody signed in to"：凭"没登录过"认申请
        self.check_deletes = ""
        self.check_finds_the_gate_changed = False  # 检查说登录流程不是装好的那个，把申请页关了
        self.form_asks_for_a_contact = True  # False：申请表上没有联系邮箱那一栏（realm 的用户资料里没有这个属性）
        self.notice_repeats_the_password = False  # 提交之后的那句话里带着申请人刚填的密码（结果里不许出现）
        self.admin_console_served = False
        self.sign_out_ends_the_session = True  # 登出结束身份源自己的会话、作废刷新令牌、通知应用
        self.sign_out_asks_for_confirmation = False
        self.provider_offers_its_own_sign_out = True  # 不带 ID 令牌打开身份源的登出地址：出确认页
        self.provider_confirms_its_own_sign_out = True  # 点了确认之后真的登出
        self.service_claims: dict[str, Any] = {}  # 服务身份令牌里多出来或被换掉的声明
        self.service_lifetime = 300
        self.secrets[SERVICE_SECRET] = json.dumps({"clientId": "coa-svc-launchpad", "clientSecret": "service-client-secret-0001",
                                                   "tokenEndpoint": f"{ISSUER}/protocol/openid-connect/token"})
        self.add_user("__first__", login=FIRST_ADMIN, email=FIRST_ADMIN_EMAIL, groups=["Admin"], secret=f"{SECRET_PREFIX}initial-admin-password")

    # -- 用户（管理函数的动作） --

    def add_user(self, _key: str, *, login: str, email: str, groups: list[str], secret: str) -> dict[str, Any]:
        temporary = f"Temp-{_next('pw')}-{hashlib.sha256(email.encode()).hexdigest()[:8]}"
        user = {"login": login, "email": email, "key": email, "password": temporary, "temporary": True, "enabled": True, "approved": True,
                "sub": f"sub-{hashlib.sha256(email.encode()).hexdigest()[:12]}", "groups": groups, "secret": secret}
        self.users[email] = user
        self.secrets[secret] = temporary
        return user

    def find(self, name: str) -> dict[str, Any] | None:
        return next((u for u in self.users.values() if name and name in (u["login"], u["email"])), None)

    # -- 申请（身份源的申请页建的账号；"申请"那个函数的动作） --

    def apply_for(self, login: str, password: str, contact: str, *, days_ago: float = 0) -> dict[str, Any]:
        """一条申请：``self.users`` 里按登录名记（它没有邮箱）。"""
        user = {"login": login, "email": f"{login}@example.com" if self.applications_carry_an_address else "", "key": login, "password": password,
                "temporary": False, "enabled": True, "approved": False, "sub": f"sub-{hashlib.sha256(login.encode()).hexdigest()[:12]}",
                "groups": [], "secret": "", "contact": contact, "created": self.env.clock.now().timestamp() - days_ago * 86400}
        self.users[login] = user
        return user

    def applications(self) -> list[dict[str, Any]]:
        return [user for user in self.users.values() if not user["approved"]]

    def switch(self) -> dict[str, Any]:
        return {"open": self.registration_open, "reason": None if self.registration_open else "closed by an operator"}

    def decide(self, user_id: str, approve: bool) -> dict[str, Any] | None:
        """窄函数的通过和拒绝：只认申请。返回被决定的账号；不是申请（或没有这个编号）是 ``None``。"""
        user = next((u for u in self.applications() if u["sub"] == user_id), None)
        if user is None:
            return None
        if approve and self.approve_lets_in:  # 占位地址、已验证，最后给标记
            del self.users[user["key"]]
            user.update(email=f"{user['login']}@{REALM}.invalid", approved=True)
            user["key"] = user["email"]
            self.users[user["key"]] = user
        if not approve and self.reject_deletes:
            del self.users[user["key"]]
        return user

    def check(self) -> dict[str, Any]:
        """定时的那次检查：按规矩开合申请页，不动任何账号——等了多久的申请都还在。"""
        if self.check_finds_the_gate_changed:
            return {"unclassified": 0, "registration": {"open": False, "reason": "gate changed",
                                                        "problem": "the realm's sign-in flow is 'browser', not the one that refuses an unapproved account"}}
        long_ago = self.env.clock.now().timestamp() - 14 * 86400
        taken = {"": [], "applications past fourteen days": [user for user in self.applications() if user["created"] < long_ago],
                 "every application": self.applications(),
                 "accounts nobody signed in to": [user for user in self.users.values() if user["approved"] and user["temporary"]]}[self.check_deletes]
        for user in taken:
            del self.users[user["key"]]
        return {"unclassified": 0, "registration": self.switch()}

    def action(self, event: dict[str, Any]) -> dict[str, Any]:
        action = event["action"]
        if "username" in event and "email" not in event:  # 按登录名找账号：申请没有邮箱
            user = self.find(event["username"])
            if action == "get-user":
                if user is None:
                    return {"username": event["username"], "exists": False}
                address = {"email": user["email"]} if user["email"] else {}
                return {"username": user["login"], **address, "exists": True, "id": user["sub"], "enabled": user["enabled"],
                        "emailVerified": bool(user["email"]) and user["approved"], "groups": user["groups"]}
            if action == "delete-user":
                if user is not None:
                    del self.users[user["key"]]
                    self.sessions = {cookie: who for cookie, who in self.sessions.items() if who != user["key"]}
                address = {"email": user["email"]} if user is not None and user["email"] else {}
                return {"username": event["username"], **address, "deleted": user is not None}
            if action == "enable-user":
                if user is not None:
                    user["enabled"] = True
                return {"username": event["username"], "found": user is not None, "enabled": True if user is not None else None}
            raise AssertionError(event)
        email = event["email"]
        user = self.users.get(email)
        if action == "add-user":
            created = user is None
            # 与身份源一致：登录名必填，临时密码的密钥按登录名命名。
            login = event["username"]
            secret = f"{SECRET_PREFIX}users/{login}"
            if user is None:
                user = self.add_user(email, login=login, email=email, groups=event.get("groups") or [], secret=secret)
            elif event.get("resetPassword"):  # 重发密码不启用账号：停用的仍是停用，回答里说出来
                user["password"] = self.secrets[secret] = f"Temp-{_next('pw')}"
                user["temporary"] = True
            return {"email": email, "created": created, "enabled": user["enabled"], "groups": user["groups"], "passwordSecretName": secret}
        if action == "get-user":
            if user is None:
                return {"email": email, "exists": False}
            known = {"id": user["sub"]} if self.get_user_gives_the_id else {}
            return {"email": email, "exists": True, **known, "enabled": user["enabled"], "emailVerified": True, "groups": user["groups"]}
        if action == "enable-user":
            if user is None:
                return {"email": email, "found": False}
            user["enabled"] = True
            return {"email": email, "found": True, "enabled": True}
        if action == "disable-user":
            if user is None:
                return {"email": email, "found": False}
            user["enabled"] = False
            if self.disable_ends_sessions:
                self.end_sessions(email)
            if self.notifies_console:
                self.env.console.session_ended(user["sub"])
            return {"email": email, "found": True, "enabled": False}
        if action == "delete-user":
            self.users.pop(email, None)
            self.secrets.pop(f"{SECRET_PREFIX}users/{(user or {}).get('login', '')}", None)
            self.sessions = {cookie: who for cookie, who in self.sessions.items() if who != email}
            return {"email": email, "deleted": user is not None}
        raise AssertionError(event)

    # -- 页面 --

    #: 缺陷开关：授权请求带了 prompt=login，身份源却照旧用现有会话直接放行（不再问密码）
    honours_prompt_login = True

    def end_sessions(self, email: str) -> None:
        self.sessions = {cookie: who for cookie, who in self.sessions.items() if who != email}
        self.refresh = {token: who for token, who in self.refresh.items() if who != email}

    def _login_page(self, tx: str, error: str = "") -> str:
        shown = f'<span id="input-error" class="pf-m-error" aria-live="polite">{error}</span>' if error else ""
        offered = (self.registration_open and not self.link_hidden) or self.link_without_the_page
        register = (f'<div id="kc-registration"><span><a href="{REALM_PATH}/login-actions/registration?client_id=launchpad-web&amp;tab_id=t1">'
                    '申请账户</a></span></div>') if offered else ""
        return (
            "<html><head><title>Sign in to platform</title></head><body><div id='kc-content'>"
            f'<form id="kc-form-login" action="{ISSUER}/login-actions/authenticate?session_code={tx}&amp;execution=e1&amp;tab_id=t1" method="post">'
            '<label for="username">Username or email</label><input id="username" name="username" type="text" value=""/>'
            '<input id="password" name="password" type="password"/>'
            f'<input type="hidden" id="id-hidden-input" name="credentialId"/>{shown}'
            f'<input name="login" id="kc-login" type="submit" value="Sign In"/></form>{register}</div></body></html>'
        )

    def _change_page(self, tx: str, login: str, error: str = "") -> str:
        shown = f'<div class="alert-error"><span class="kc-feedback-text">{error}</span></div>' if error else ""
        return (
            "<html><head><title>Update password</title></head><body>"
            f'{shown}<form id="kc-passwd-update-form" action="{ISSUER}/login-actions/required-action?session_code={tx}&amp;execution=UPDATE_PASSWORD" method="post">'
            f'<input type="text" id="username" name="username" value="{login}" readonly="readonly" style="display:none;"/>'
            '<input type="password" id="password" name="password" style="display:none;"/>'
            '<input type="password" id="password-new" name="password-new"/><input type="password" id="password-confirm" name="password-confirm"/>'
            '<input type="submit" value="Submit"/></form></body></html>'
        )

    def _application_page(self, tx: str, error: str = "") -> str:
        shown = f'<span id="input-error-username" class="pf-m-error" aria-live="polite">{error}</span>' if error else ""
        contact = '<input type="text" id="contactEmail" name="contactEmail" value=""/>' if self.form_asks_for_a_contact else ""
        return (
            "<html><head><title>申请账户</title></head><body><div id='kc-content'>"
            f'<form id="kc-register-form" action="{ISSUER}/login-actions/registration?session_code={tx}&amp;execution=e2&amp;tab_id=t1" method="post">'
            f'<input type="text" id="username" name="username" value=""/>{shown}'
            '<input type="password" id="password" name="password"/><input type="password" id="password-confirm" name="password-confirm"/>'
            f'{contact}<input type="hidden" name="locale" value="zh-CN"/>'
            '<input type="submit" value="提交申请"/></form></div></body></html>'
        )

    def _error_page(self, text: str) -> tuple[int, list[tuple[str, str]], str]:
        body = f'<html><head><title>We are sorry</title></head><body><div class="alert-error"><span class="kc-feedback-text">{text}</span></div></body></html>'
        return _html(400, body)

    def _finish(self, tx: dict[str, Any], email: str) -> tuple[int, list[tuple[str, str]], str]:
        """登录成功：开身份源自己的会话，带着授权码回应用。"""
        session = _next("kc-session-")
        self.sessions[session] = email
        return self._code(tx, email, [("Set-Cookie", f"KEYCLOAK_IDENTITY={session}; Path={REALM_PATH}/; HttpOnly; Secure; SameSite=None")],
                          fresh=True)

    #: 最近一次换出身份的授权码，是不是当场输了密码才发的（不是：身份源拿已有的会话直接放行）
    redeemed_fresh = False

    def _code(self, tx: dict[str, Any], email: str, headers: list[tuple[str, str]] | None = None, *,
              fresh: bool = False) -> tuple[int, list[tuple[str, str]], str]:
        code = _next("code-")
        self.codes[code] = {"email": email, "fresh": fresh, **{key: tx[key] for key in ("client_id", "redirect_uri", "challenge")}}
        query = urllib.parse.urlencode({"state": tx["state"], "code": code, "iss": ISSUER})
        return _redirect(f"{tx['redirect_uri']}?{query}", headers)

    def handle(self, method: str, path: str, query: dict[str, str], headers: dict[str, str], form: dict[str, str]) -> tuple[int, list[tuple[str, str]], str]:
        if not path.startswith(REALM_PATH + "/"):
            served = self.admin_console_served and path.startswith(("/idp/admin/", "/idp/realms/master/"))
            return _html(200 if served else 404, "<html><body>admin console</body></html>" if served else "<html><body>not found</body></html>")
        sub = path[len(REALM_PATH):]
        if sub == "/.well-known/openid-configuration":
            return _json(200, {
                "issuer": self.reported_issuer,
                "authorization_endpoint": f"{ISSUER}/protocol/openid-connect/auth",
                "token_endpoint": f"{ISSUER}/protocol/openid-connect/token",
                "end_session_endpoint": f"{ISSUER}/protocol/openid-connect/logout",
                # 申请页开着，身份源才说它收"建账号"的请求
                "prompt_values_supported": ["none", "login", "consent", *(["create"] if self.registration_open else [])],
            })
        if sub == "/protocol/openid-connect/registrations" and not self.registration_open:
            if not self.form_without_the_page:
                return self._error_page("Registration not allowed")
            return _html(200, '<html><body><form action="/x" method="post"><input name="email"/><input name="password"/>'
                              '<input name="password-confirm"/></form></body></html>')
        if sub == "/login-actions/registration" and method == "GET":  # 登录页上的链接：同一个登录事务
            tx = _cookies(headers).get("AUTH_SESSION_ID", "")
            if not self.registration_open or tx not in self.pending:
                return self._error_page("Registration not allowed")
            return _html(200, self._application_page(tx))
        if sub == "/login-actions/registration" and method == "POST":
            tx = self.pending.get(query.get("session_code", ""))
            if not self.registration_open or tx is None:
                return self._error_page("Registration not allowed")
            login, password = form.get("username", ""), form.get("password", "")
            fits = len(login) in range(3, 33) and login == login.lower() and login.replace(".", "").replace("_", "").replace("-", "").isalnum()
            if not fits or self.find(login) is not None:  # 重名和不合规是同一句话
                return _html(200, self._application_page(query["session_code"], "这个登录名不能用。"))
            if len(password) < 12 or password != form.get("password-confirm") or "@" not in form.get("contactEmail", ""):
                return _html(200, self._application_page(query["session_code"], "请检查密码和联系邮箱。"))
            user = self.apply_for(login, password, form["contactEmail"])
            if self.registering_signs_in:
                return self._finish(tx, user["key"])
            said = f"{APPLIED}（密码：{password}）" if self.notice_repeats_the_password else APPLIED
            return _json(401, {"error": said})  # 不回跳、不发授权码、不开会话
        if sub == "/protocol/openid-connect/logout/logout-confirm" and method == "POST":
            # 这个人自己在身份源的登出页上点了确认
            email = self.sessions.get(form.get("session_code", "").removeprefix("out-"))
            if email is None or "confirmLogout" not in form or not self.provider_confirms_its_own_sign_out:
                return self._error_page("Logout failed")
            if self.sign_out_ends_the_session:
                self.end_sessions(email)
                if self.notifies_console:
                    self.env.console.session_ended(self.users[email]["sub"])
            return _html(200, "<html><head><title>Signed out</title></head><body>You are logged out</body></html>")
        if sub == "/protocol/openid-connect/logout":
            hint = query.get("id_token_hint", "")
            if not hint:  # 浏览器手里没有 ID 令牌：身份源先问一句
                identity = _cookies(headers).get("KEYCLOAK_IDENTITY", "")
                if identity not in self.sessions or not self.provider_offers_its_own_sign_out:
                    return _html(200, "<html><head><title>Signed out</title></head><body>You are logged out</body></html>")
                return _html(200, f'<html><body><p>Do you want to log out?</p><form action="{ISSUER}/protocol/openid-connect/logout/logout-confirm" method="POST">'
                                  f'<input type="hidden" name="session_code" value="out-{identity}"/>'
                                  '<input name="confirmLogout" id="kc-logout" type="submit" value="Logout"/></form></body></html>')
            email = hint.removeprefix("hint-") if hint.startswith("hint-") else None
            if email is None or email not in self.users:
                return self._error_page("Invalid parameter: id_token_hint")
            if self.sign_out_asks_for_confirmation:
                return _html(200, '<html><body><form action="/idp/x" method="post"><input type="submit" id="kc-logout"/></form></body></html>')
            if self.sign_out_ends_the_session:
                self.end_sessions(email)
                if self.notifies_console:
                    self.env.console.session_ended(self.users[email]["sub"])
            back = query.get("post_logout_redirect_uri")
            return _redirect(back) if back else _html(200, "<html><head><title>Signed out</title></head><body>You are logged out</body></html>")
        if sub in ("/protocol/openid-connect/auth", "/protocol/openid-connect/registrations"):
            client = self.clients.get(query.get("client_id", ""))
            if client is None:
                return self._error_page("Client not found.")
            if query.get("redirect_uri") not in client["redirects"]:
                return self._error_page("Invalid parameter: redirect_uri")
            if query.get("code_challenge_method") != "S256" or not query.get("code_challenge"):
                return self._error_page("Missing parameter: code_challenge_method")
            tx = {"client_id": query["client_id"], "redirect_uri": query["redirect_uri"], "state": query.get("state", ""),
                  "challenge": query["code_challenge"]}
            if sub.endswith("/registrations") or (query.get("prompt") == "create" and self.registration_open):
                key = _next("tx-")
                self.pending[key] = tx
                return _html(200, self._application_page(key), [("Set-Cookie", f"AUTH_SESSION_ID={key}; Path={REALM_PATH}/; HttpOnly; Secure")])
            email = self.sessions.get(_cookies(headers).get("KEYCLOAK_IDENTITY", ""))
            asks_again = query.get("prompt") == "login" and self.honours_prompt_login
            if email and self.users.get(email, {}).get("enabled") and not asks_again:
                return self._code(tx, email)  # 会话还在：不出表单
            key = _next("tx-")
            self.pending[key] = tx
            return _html(200, self._login_page(key), [("Set-Cookie", f"AUTH_SESSION_ID={key}; Path={REALM_PATH}/; HttpOnly; Secure")])
        if sub == "/login-actions/authenticate" and method == "POST":
            tx = self.pending.get(query.get("session_code", ""))
            if tx is None:
                return self._error_page("Your login attempt timed out.")
            user = self.find(form.get("username", ""))
            accepted = {user["password"]} | (set() if self.old_password_dies else {self.replaced.get(user["email"])}) if user else set()
            locked = bool(user) and self.brute_force_protected and self.failures.get(user["key"], 0) >= self.lockout_after
            if user is None or locked or (form.get("password") not in accepted and not self.accepts_any_password):
                self.failed_sign_ins += 1
                if user is not None:
                    self.failures[user["key"]] = self.failures.get(user["key"], 0) + 1
                return _html(200, self._login_page(query["session_code"], "Invalid username or password."))
            self.failures.pop(user["key"], None)
            if not user["enabled"]:
                return _html(200, self._login_page(query["session_code"], "Account is disabled, contact your administrator."))
            if not user["approved"] and self.gate_holds:  # 密码对了，但还没被批准：没有授权码，没有会话
                return _json(401, {"error": WAITING})
            if user["temporary"] and self.temporary_password_forces_change:
                tx["user"] = user["key"]
                return _html(200, self._change_page(query["session_code"], user["login"]))
            return self._finish(tx, user["key"])
        if sub == "/login-actions/required-action" and method == "POST":
            tx = self.pending.get(query.get("session_code", ""))
            if tx is None or "user" not in tx:
                return self._error_page("Your login attempt timed out.")
            user = self.users[tx["user"]]
            new = form.get("password-new", "")
            if new != form.get("password-confirm") or len(new) < 12:
                return _html(200, self._change_page(query["session_code"], user["login"], "Invalid password: minimum length 12."))
            self.replaced[user["email"]] = user["password"]
            user["password"], user["temporary"] = new, False
            return self._finish(tx, user["email"])
        if sub == "/protocol/openid-connect/token" and method == "POST":
            return self._token(headers, form)
        return _html(404, "<html><body>not found</body></html>")

    def redeem(self, code: str, client_id: str, redirect_uri: str, verifier: str) -> dict[str, Any] | None:
        """授权码换身份（控制台后端在进程里直接调；也是令牌端点的核心）。授权码只能用一次。"""
        issued = self.codes.pop(code, None)
        if issued is None or (issued["client_id"], issued["redirect_uri"]) != (client_id, redirect_uri):
            return None
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        if challenge != issued["challenge"]:
            return None
        self.redeemed_fresh = bool(issued.get("fresh"))
        return self.users.get(issued["email"])

    def _token(self, headers: dict[str, str], form: dict[str, str]) -> tuple[int, list[tuple[str, str]], str]:
        client = self.clients.get(form.get("client_id", ""), {})
        cors = [("Access-Control-Allow-Origin", headers["Origin"])] if headers.get("Origin") in client.get("origins", []) else []
        now = int(self.env.clock.now().timestamp())
        if form.get("grant_type") == "client_credentials":
            wanted = json.loads(self.secrets[SERVICE_SECRET])
            if (form.get("client_id"), form.get("client_secret")) != (wanted["clientId"], wanted["clientSecret"]):
                return _json(401, {"error": "unauthorized_client"})
            claims = {"iss": ISSUER, "sub": PRINCIPAL, "aud": ["coa-mcp-service"], "azp": wanted["clientId"], "scope": "service",
                      "iat": now, "exp": now + self.service_lifetime, **self.service_claims}
            return _json(200, {"access_token": f"{_b64({'alg': 'RS256'})}.{_b64(claims)}.{_next('signature')}", "token_type": "Bearer", "expires_in": 300})
        if form.get("grant_type") == "password":  # 直接递密码：realm 的客户端都不收
            user = self.find(form.get("username", ""))
            if form.get("client_id") not in self.password_grant_clients or user is None or user["password"] != form.get("password"):
                known = form.get("client_id") in self.clients
                return _json(401 if form.get("client_id") == "launchpad-web" else 400,
                             {"error": "unauthorized_client" if known else "invalid_client", "error_description": "Client not allowed for direct access grants"})
        elif form.get("grant_type") == "refresh_token":
            email = self.refresh.get(form.get("refresh_token", ""))
            if email is None:
                return _json(400, {"error": "invalid_grant"}, cors)
            user = self.users[email]
        else:
            user = self.redeem(form.get("code", ""), form.get("client_id", ""), form.get("redirect_uri", ""), form.get("code_verifier", ""))
            if form.get("grant_type") != "authorization_code" or user is None:
                return _json(400, {"error": "invalid_grant"}, cors)
        claims = {"iss": ISSUER, "aud": form["client_id"], "azp": form["client_id"], "sub": user["sub"], "email": user["email"],
                  "email_verified": True, "groups": user["groups"], "iat": now, "exp": now + 3600}
        token = f"{_b64({'alg': 'RS256'})}.{_b64(claims)}.{_next('signature')}"
        self.tokens[token] = user["key"]
        refresh = _next("refresh-")
        self.refresh[refresh] = user["key"]
        return _json(200, {"id_token": token, "access_token": token + "a", "refresh_token": refresh, "token_type": "Bearer", "expires_in": 3600}, cors)


# ---- 控制台 --------------------------------------------------------------------------------


class Console:
    """假的 Launchpad 后端，加上控制台地址上给数据页面用的三样（入口文档、运行时配置、转给 COA 的接口）。"""

    def __init__(self, env: Env) -> None:
        self.env = env
        self.admin_user, self.admin_password, self.admin_epoch = BUILTIN_ADMIN, CONSOLE_PASSWORD, 0
        self.reserved_names: set[str] = set()
        self.users: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.transactions: dict[str, dict[str, Any]] = {}
        self.credentials: dict[str, dict[str, Any]] = {}  # 本人的 /v1 访问凭证：编号 → {id, name, value, owner, epoch}
        self.pairings: dict[str, dict[str, Any]] = {}  # 设备码 → {user_code, name, status, owner, epoch}
        self.confirmations: dict[str, dict[str, Any]] = {}  # 确认用的事务（重新输密码那一趟）
        self.providers: dict[str, dict[str, Any]] = {}
        self.models: dict[str, dict[str, Any]] = {}
        self.agents: dict[str, dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.failed_local_sign_ins = 0
        self.next_directory_check = env.clock.now().timestamp() + 900
        self.platform_gateway = GATEWAY_ID
        self.runtime_config: dict[str, Any] | None = {  # 主机生成的那一份（launchpad/infra/ec2/data-pages.sh）
            "region": wiring_fakes.REGION, "apiEndpoint": "/api/coa/data", "agentCoreEndpoint": "/api/coa/agentcore/serve/",
            "entryCaCertificateUrl": "/downloads/coa-entry-ca.pem", "mcpEndpoint": f"{ENTRY}/agentcore/mcp/",
            "authority": ISSUER, "clientId": "coa-mcp-cli",
        }
        self.deploy_polls = 3
        self.deploy_outcome = "active"
        self.agent_text = "The answer is 42."
        self.model_exists: bool | None = True
        self.model_tools = True
        self.provider_probe = "ok"
        self.parameter_holds_key = True
        self.registered_key_is_stale = False  # 凭据登记时参数里是一把错的密钥，之后参数换成了对的：重登一次才生效
        self.registers_the_current_key = True  # 缺陷：重登之后凭据提供方里还是旧版本的密钥
        # 开关：产品缺陷
        self.sso_configured = True
        self.sso_issuer = ISSUER  # 控制台把登录交给谁
        self.applications_function = True  # 主机知道"申请"那个函数的名字；False：这个控制台不管申请（接口都是 404）
        self.applications_unavailable = False  # 缺陷：那个函数问不到（主机角色没有调用它的权限）
        self.apply_asks_for_the_page = True  # 缺陷（False）："申请账户"把人送到了普通的登录页（授权请求里没有 prompt=create）
        self.lists_applications = True  # 缺陷（False）：申请在身份源里，管理员的列表里却没有
        self.approved_applicants_role = "member"  # 缺陷："admin"：批准一条申请就多了一个控制台管理员
        self.credentials_are_private = True
        self.confirmation_asks_for_the_password = True  # 缺陷（False）：确认配对时不让身份源重新问密码
        # 缺陷（False）：身份源拿浏览器里已有的会话答复（没有当场输密码）也算确认——
        # 授权地址里的 prompt=login 和 max_age=0 是经过浏览器的，去掉它们就是这种答复
        self.confirmation_needs_a_new_authentication = True
        self.credential_is_handed_over_once = True  # 缺陷（False）：同一个设备码能把凭证取两次
        self.revoked_workspace_is_refused = True
        self.sessions_are_private = True
        self.observability_shows_others_conversations = False  # 缺陷：可观测页把别人的对话原文给了另一个成员
        self.tool_answers = True
        self.memory_recalls = True
        self.trace_polls = 2  # 追踪要查几次才出现；None 是一直不出现
        self.trace_model_spans_after: int | None = 0  # 模型和运行时的跨度比头几条晚几次查询到；None 是一直没有
        # 数据页面（coa/docs/cn/interfaces/entry.md）：主机的 nginx 加控制台后端。每个开关关掉（或打开）是一种缺陷
        self.data_pages_need_a_session = True  # 转发前由控制台确认会话
        self.data_pages_follow_the_account = True  # 每个请求都重新核对账号（到期、停用、登出），不靠缓存的令牌
        self.data_pages_refuse_the_builtin_administrator = True
        self.data_pages_require_the_marker = True  # 写请求要带标记头
        self.data_pages_check_fetch_site = True  # Sec-Fetch-Site 说是别的站点就拒绝
        self.data_pages_check_origin = True  # Origin 是别的来源就拒绝
        self.data_pages_leak = ""  # 缺陷：后端给 nginx 的令牌出现在应答里："header"（那个头本身）、"other-header"、"body"
        self.authorize_answers_outside: tuple[int, str] | None = None  # 缺陷：问令牌的地址对外有回答（状态码，代码）
        self.data_pages_refusal = (401, "auth.required")  # 没有会话时答什么；别的值是缺陷（比如把"确认不了"当成拒绝）
        self.data_pages_override_the_clients_token = True  # 客户端自己带的 Authorization 不算数
        self.coa_api_prefix_forwards = False  # 缺陷：/coa/api/ 这个前缀也在转发（转发的前缀只有 /api/coa/data/）
        self.credential_counts_as_a_session = ""  # 缺陷：/v1 访问凭证放在 "bearer" 或 "cookie" 里，也当成它主人的会话
        self.expiry_is_a_one_off_sign_out = False  # 缺陷：到期只是把当时的会话结束一次，之后再登录照常
        self.bearer_counts_as_the_session = False  # 缺陷：会话 Cookie 的值放在 Authorization 里也认
        self.v1_accepts_session_values = False  # 缺陷：公开接口把会话 Cookie 的值也当访问凭证
        self.forwarded_as: list[str | None] = []  # 每次转发到 COA 时用的是谁的身份
        self.expiry_ends_live_sessions = True
        self.expired_may_sign_in = False
        self.sso_limit: int | None = None  # 缺陷：发起登录超过这么多次之后被限流
        self.sso_started = 0
        self.chats: dict[str, dict[str, Any]] = {}  # 对话编号 → {agent, owner, facts, polls}
        self.first_sign_in_waits = True
        self.delete_reaches_the_provider = True  # False（缺陷）：只删控制台的一行
        self.logout_revokes = True
        self.directory_configured = True  # 知道身份源管理函数的名字
        self.disable_stops_credentials = True
        self.members_see_users = False
        self.new_members_may_build = False
        self.building_is_gated = True
        self.trying_a_tool_is_gated = True
        self.local_form_accepts_provider_accounts = False
        self.cookie_flags = "HttpOnly; Secure; SameSite=lax"
        self.forwards_coa_api = True
        self.guards_the_last_administrator = True  # 产品的规则；False 是与它不符的假设：随时可以改回成员
        self.invoke_is_recorded = True  # 产品的规则：同步的 /invoke 也记对话；False 是与它不符的假设：只返回回答
        self.targets_not_in_the_registry: set[str] = set()  # 网关上有这个目标，注册中心里却没有可挂载的记录
        self.delete_answers = True  # False：删除请求一直没有应答（删 runtime 要很久），但确实删掉了
        self.delete_removes = True  # False：删除答了 200，Agent 还在
        self.admin_signed_out_elsewhere_during_deploy = False  # True：等部署的时候别人用内置管理员登出了一次
        self.admin_signed_out_elsewhere_during_delete = False  # True：删除的那两分钟里别人用内置管理员登出了一次，它的所有会话都失效
        self.tool_call_error: tuple[int, str] | None = None  # "试调一个工具"答的不是工具结果（网关拒绝、令牌换不出来）
        self.names_the_interceptors_reason = True  # False（缺陷）：拦截器的拒绝答成 400 gateway.rpc_error

    # -- 身份 --

    def _expired(self, row: dict[str, Any]) -> bool:
        return bool(row.get("expires_at")) and row["expires_at"] <= self.env.clock.now().timestamp()

    def _identity(self, cookies: dict[str, str]) -> dict[str, Any] | None:
        session = self.sessions.get(cookies.get("launchpad_session", ""))
        if session is None and self.credential_counts_as_a_session == "cookie":
            return self._owner_of_the_credential(cookies.get("launchpad_session", ""))
        if session is None:
            return None
        if session["user_id"] is None:
            return {"admin": True} if session["epoch"] == self.admin_epoch else None
        row = self.users.get(session["user_id"])
        if row is None or row["status"] != "active" or row["epoch"] != session["epoch"]:
            return None
        if self._expired(row) and self.expiry_ends_live_sessions and not self.expiry_is_a_one_off_sign_out:
            return None
        return row

    def _owner_of_the_credential(self, value: str) -> dict[str, Any] | None:
        """访问凭证现在代表的人：账号在用、没到期，并且凭证是在这个账号现在这一代会话里确认的（登出、登出通知、停用都换代）。"""
        credential = next((c for c in self.credentials.values() if c["value"] == value), None)
        row = self.users.get(credential["owner"]) if credential else None
        if row is not None and credential.get("survives_disable"):
            return row
        if row is None or row["status"] != "active" or self._expired(row):
            return None
        if credential["epoch"] != row["epoch"] and self.disable_stops_credentials:
            return None
        return row

    def _data_pages(self, method: str, path: str, cookies: dict[str, str], headers: dict[str, str]) -> tuple[int, list[tuple[str, str]], str]:
        """主机 nginx 加控制台后端：会话决定放不放，令牌由后端加上，客户端自己带的不算数。"""
        identity = self._identity(cookies)
        bearer = headers.get("Authorization", "").removeprefix("Bearer ")
        if identity is None and not self.data_pages_follow_the_account:
            # 缺陷：只认 Cookie 是这里发过的，不再看账号现在的状态（等于拿缓存的令牌继续转发）
            session = self.sessions.get(cookies.get("launchpad_session", ""))
            identity = self.users.get(session["user_id"]) if session and session["user_id"] else None
        if identity is None and self.credential_counts_as_a_session == "bearer":
            identity = self._owner_of_the_credential(bearer)
        if identity is None and self.bearer_counts_as_the_session:
            identity = self._identity({"launchpad_session": bearer})
        if identity is None and self.data_pages_need_a_session:
            return _json(self.data_pages_refusal[0], {"code": self.data_pages_refusal[1], "message": "Sign in to the console first."})
        if identity is not None and identity.get("admin") is True:
            if self.data_pages_refuse_the_builtin_administrator:
                return _json(403, {"code": "data_pages.no_identity", "message": "The built-in administrator cannot use the data pages."})
            identity = None  # 缺陷：没有身份源账号的人也被转发了
        cross = (headers.get("Sec-Fetch-Site", "same-origin") != "same-origin" and self.data_pages_check_fetch_site) or (
            headers.get("Origin", CONSOLE) != CONSOLE and self.data_pages_check_origin)
        unmarked = method not in ("GET", "HEAD") and headers.get("X-Launchpad-Data") != "1"
        if cross or (unmarked and self.data_pages_require_the_marker):
            return _json(403, {"code": "data_pages.cross_site", "message": "This request did not come from the console."})
        # 缺陷"转发不看会话"：没有会话的请求也以某个身份到了 COA
        user = identity["email"] if identity else FIRST_ADMIN_EMAIL
        if not self.data_pages_override_the_clients_token and "Authorization" in headers:
            user = None  # 缺陷：客户端带来的令牌原样到了 COA，COA 不认它
        self.forwarded_as.append(user)
        if method not in ("GET", "HEAD"):
            return _json(400, {"message": "the request body is not valid"})  # 到了 COA：写请求没有带合适的内容
        status, answered, body = self.env.coa_api(path, user)
        if self.data_pages_leak == "header":
            answered = [*answered, ("X-Coa-Authorization", "Bearer not-shaped-like-a-token-but-still-the-header")]
        elif self.data_pages_leak == "other-header":
            answered = [*answered, ("X-Debug-Upstream-Authorization", "Bearer " + _token_shaped())]
        elif self.data_pages_leak == "body" and path == "/namespaces":
            body = json.dumps({**json.loads(body), "debug": {"forwarded_with": _token_shaped()}})
        return status, answered, body

    def _session(self, user_id: str | None, epoch: int) -> tuple[str, str]:
        value = _next("session-")
        self.sessions[value] = {"user_id": user_id, "epoch": epoch}
        name, path = product_source.session_cookie()  # 后端 auth.py 的名字和路径
        return "Set-Cookie", f"{name}={value}; Max-Age=28800; Path={path}; {self.cookie_flags}"

    def session_ended(self, subject: str) -> None:
        """身份源的登出通知：这个身份的会话结束；再去问身份源这个人还能不能登录。"""
        for row in self.users.values():
            if row["idp_sub"] == subject:
                row["epoch"] += 1
                self._ask_directory(row)

    def _ask_directory(self, row: dict[str, Any]) -> None:
        if not self.directory_configured:
            return
        answer = self.env.idp.action({"action": "get-user", "email": row["email"]})
        if answer.get("exists") and answer.get("enabled"):
            return
        row["status"] = "disabled"
        row["epoch"] += 1
        if not self.disable_stops_credentials:  # 缺陷：停用之后凭证照旧（这里模拟成"账号状态不管"）
            for credential in self.credentials.values():
                if credential["owner"] == row["id"]:
                    credential["survives_disable"] = True

    def _periodic(self) -> None:
        if self.env.clock.now().timestamp() < self.next_directory_check:
            return
        self.next_directory_check = self.env.clock.now().timestamp() + 900
        for row in list(self.users.values()):
            if row["status"] == "active":
                self._ask_directory(row)

    def _may_build(self, row: dict[str, Any] | None) -> bool:
        # 控制台的默认值：成员没有被显式授予就不能建 Agent（launchpad 的 users.PERMISSION_DEFAULTS）
        return row is not None and (row["role"] == "admin" or row.get("may_deploy", self.new_members_may_build))

    def _out(self, row: dict[str, Any]) -> dict[str, Any]:
        state = "expired" if row["status"] == "active" and self._expired(row) else row["status"]
        permissions = {"agents.deploy": self._may_build(row), "agents.delete": self._may_build(row)}
        return {key: row[key] for key in ("id", "username", "email", "role", "status", "workspaces")} | {
            "state": state, "days_remaining": 0 if state == "expired" else (7 if row.get("expires_at") else None), "permissions": permissions}

    def handle(self, method: str, path: str, query: dict[str, str], headers: dict[str, str], body: Any) -> tuple[int, list[tuple[str, str]], str]:
        self._periodic()
        cookies = _cookies(headers)
        if path == "/runtime-config.json":
            return _json(200, self.runtime_config) if self.runtime_config is not None else _html(404, "not found")
        if path == "/api/coa/authorize":  # 只供主机 nginx 询问；对外不存在
            if self.authorize_answers_outside is None:
                return _json(404, {"code": "not_found"})
            return _json(self.authorize_answers_outside[0], {"code": self.authorize_answers_outside[1]})
        if path.startswith("/api/coa/data/"):
            if not self.forwards_coa_api:
                return _html(200, self.index())  # 没有转发：单页应用的入口文档盖住了它
            return self._data_pages(method, path[len("/api/coa/data"):], cookies, headers)
        if path.startswith("/coa/"):
            if self.coa_api_prefix_forwards and path.startswith("/coa/api/"):
                return self._data_pages(method, path[len("/coa/api"):], cookies, headers)
            return _json(404, {"code": "not_found"})
        if path.startswith("/v1/"):
            return self._v1(method, path, headers, body)
        if not path.startswith("/api/"):
            return _html(200, self.index())
        if path.startswith(("/api/auth/api-credentials", "/api/auth/pairings")):
            return self._api_access(method, path, query, cookies, self._identity(cookies), body)
        if path.startswith("/api/auth/"):
            return self._auth(method, path, query, cookies, body)
        identity = self._identity(cookies)
        if identity is None:
            return _json(401, {"code": "auth.required"})
        if headers.get("X-Workspace") != WORKSPACE:
            return _json(404, {"code": "workspace.not_found"})
        is_admin = identity.get("admin") is True or identity.get("role") == "admin"
        if path.startswith("/api/users"):
            if not is_admin and not self.members_see_users:
                return _json(403, {"code": "auth.forbidden"})
            return self._users(method, path, query, body)
        if not is_admin and WORKSPACE not in identity.get("workspaces", []) and self.revoked_workspace_is_refused:
            return _json(403, {"code": "workspace.forbidden"})
        if method == "POST" and path.startswith("/api/chat/"):  # 对话页的一轮：事件流，记进对话
            agent = self.agents.get(path.split("/")[3])
            if agent is None or agent["status"] != "active":
                return _json(404, {"code": "agent.not_found"})
            text, session_id = self._answer(agent, body, identity, listed=True)
            frames = [("meta", {"session_id": session_id, "agent": agent["name"], "mode": "buffered"}), ("delta", {"text": text}), ("done", {"latency_ms": 900})]
            return 200, [("Content-Type", "text/event-stream")], "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in frames)
        if path.startswith("/api/chat/") or path.startswith("/api/traces/"):
            return self._chats(path, query, identity, is_admin)
        if path.startswith("/api/workspaces/") and path.endswith("/settings/visibility"):
            return _json(200, {"resource_visibility": "isolated"})
        if path.startswith("/api/observability/"):
            return self._observability(path, query, identity, is_admin)
        if path == "/api/tools/call" and method == "POST":
            if self.trying_a_tool_is_gated and not is_admin and not self._may_build(identity):  # 试调工具要"部署"权限
                return _json(403, {"code": "auth.permission_required", "detail": {"permission": "agents.deploy"}})
            if self.tool_call_error is not None:
                return _json(self.tool_call_error[0], {"code": self.tool_call_error[1]})
            unsealed = self.env.unsealed(identity)
            if unsealed is not None:  # 挂着拦截器，这个人没有封进去的令牌：拦截器拒，调用到不了 COA
                denial = product_source.interceptor_denial("no_user_token", unsealed)
                if not self.names_the_interceptors_reason:  # 缺陷：网关的错误原样答成 400
                    return _json(400, {"code": "gateway.rpc_error", "message": denial["message"], "detail": denial})
                source = product_source.interceptor()
                reason = source["coa_refusal_reason"]("no_user_token", unsealed)
                passing = reason in ("token_unavailable", "seal_unavailable", "sealed_token_unreadable")
                return _json(503 if passing else 403, {
                    "code": "gateway.data_identity_required", "message": source["coa_refusal_text"]("no_user_token", unsealed),
                    "detail": {"reason": reason, "tool": body["name"], "decision_id": denial["data"]["decision_id"]}})
            return _json(200, self.env.tool_for(identity, body["name"], body.get("arguments") or {}))
        if path == "/api/registry/import-gateway/preview":
            return _json(200, {"gateways": [{"gateway_id": self.platform_gateway, "platform": True}, {"gateway_id": "other-gw-0123456789", "platform": False}]})
        if path == "/api/registry/attachables":
            names = [target["name"] for target in self.env.wiring.targets if target["status"] == "READY"]
            rows = [{"name": name, "gateway": True, "record_id": f"record-{name}", "gateway_id": self.platform_gateway, "attachable": True}
                    for name in names if name not in self.targets_not_in_the_registry]
            return _json(200, {"mcp_servers": rows, "skills": [], "agents": []})
        if path.startswith("/api/settings/model-providers"):
            return self._models(method, path, body) if is_admin else _json(403, {"code": "auth.forbidden"})
        if path.startswith("/api/agents") or path.startswith("/api/jobs/"):
            return self._agents(method, path, body, identity)
        return _json(404, {"code": "not_found"})

    def index(self) -> str:
        return '<!doctype html><html><head><title>Launchpad</title></head><body><div id="root"></div></body></html>'

    def _auth(self, method: str, path: str, query: dict[str, str], cookies: dict[str, str], body: Any) -> tuple[int, list[tuple[str, str]], str]:
        identity = self._identity(cookies)
        if path == "/api/auth/status":
            fields: dict[str, Any] = {"username": None, "user_id": None, "role": None, "email": None}
            if identity is not None and identity.get("admin"):
                fields = {"username": self.admin_user, "user_id": None, "role": "admin", "email": None}
            elif identity is not None:
                fields = {"username": identity["username"], "user_id": identity["id"], "role": identity["role"], "email": identity["email"]}
            sso = "/api/auth/oidc/login" if self.sso_configured else None
            # 身份源上一次说它收申请，登录页才出"申请账户"
            applies = "/api/auth/oidc/apply" if self.sso_configured and self.applications_function and self.env.idp.registration_open else None
            return _json(200, {"auth_required": True, "authenticated": identity is not None, "sso_login_url": sso, "apply_url": applies, **fields})
        if path == "/api/auth/login" and method == "POST":
            local = self.local_form_accepts_provider_accounts and self.env.idp.find(body.get("username", ""))
            if local and local["password"] == body.get("password"):
                row = next(r for r in self.users.values() if r["email"] == local["email"])
                return _json(200, {"ok": True}, [self._session(row["id"], row["epoch"])])
            if (body.get("username"), body.get("password")) != (self.admin_user, self.admin_password):
                self.failed_local_sign_ins += 1
                return _json(401, {"code": "auth.invalid_credentials"})
            return _json(200, {"ok": True, "auth_required": True}, [self._session(None, self.admin_epoch)])
        if path == "/api/auth/logout" and method == "POST":
            if identity is None:
                return _json(401, {"code": "auth.required"})
            if self.logout_revokes:
                if identity.get("admin"):
                    self.admin_epoch += 1
                else:
                    identity["epoch"] += 1
            name, path = product_source.session_cookie()
            cleared = ("Set-Cookie", f"{name}=; Max-Age=0; Path={path}; HttpOnly; Secure; SameSite=lax")
            hint = urllib.parse.urlencode({"id_token_hint": f"hint-{identity.get('email')}", "post_logout_redirect_uri": f"{CONSOLE}/"})
            logout_url = None if identity.get("admin") else f"{ISSUER}/protocol/openid-connect/logout?{hint}"
            return _json(200, {"ok": True, "logout_url": logout_url}, [cleared])
        if path in ("/api/auth/oidc/login", "/api/auth/oidc/apply"):
            if not self.sso_configured:
                return _json(404, {"code": "auth.oidc_disabled"})
            if path.endswith("/apply") and not self.applications_function:
                return _json(404, {"code": "applications.not_supported"})
            self.sso_started += 1
            if self.sso_limit is not None and self.sso_started > self.sso_limit:
                return _json(429, {"code": "auth.rate_limited"})
            key, verifier = _next("lptx-"), _next("verifier-") * 4
            self.transactions[key] = {"verifier": verifier, "state": _next("state-"), "next": query.get("next", "/")}
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            request = {"response_type": "code", "client_id": "launchpad-web", "redirect_uri": f"{CONSOLE}/api/auth/oidc/callback",
                       "scope": "openid email profile", "state": self.transactions[key]["state"], "code_challenge": challenge,
                       "code_challenge_method": "S256", "max_age": "28800", **({"prompt": "create"} if path.endswith("/apply") and self.apply_asks_for_the_page else {})}
            cookie = ("Set-Cookie", f"launchpad_oidc_tx={key}; Max-Age=600; Path=/api/auth; HttpOnly; Secure; SameSite=lax")
            return _redirect(f"{self.sso_issuer}/protocol/openid-connect/auth?{urllib.parse.urlencode(request)}", [cookie])
        if path == "/api/auth/oidc/callback":
            confirmed = self._confirmed(query, cookies, identity)
            if confirmed is not None:
                return confirmed
            gone = ("Set-Cookie", "launchpad_oidc_tx=; Max-Age=0; Path=/api/auth")
            tx = self.transactions.pop(cookies.get("launchpad_oidc_tx", ""), None)
            if tx is None or tx["state"] != query.get("state"):
                return _redirect("/?auth_error=auth.oidc_state", [gone])
            user = self.env.idp.redeem(query.get("code", ""), "launchpad-web", f"{CONSOLE}/api/auth/oidc/callback", tx["verifier"])
            if user is None:
                return _redirect("/?auth_error=auth.oidc_exchange", [gone])
            row = next((r for r in self.users.values() if r["idp_sub"] == user["sub"]), None)
            if row is None:
                # 只有内置管理员的名字被留出来（local-admin）；reserved_names 是缺陷开关：内置管理员也叫 admin，占着这个名字
                taken = {r["username"] for r in self.users.values()} | {self.admin_user} | self.reserved_names
                name = user["login"].split("@")[0]
                username = name if name not in taken else next(f"{name}-{n}" for n in itertools.count(2) if f"{name}-{n}" not in taken)
                row = {"id": _next("user-"), "username": username, "email": user["email"], "role": "member",
                       "status": "pending" if self.first_sign_in_waits else "active", "workspaces": [] if self.first_sign_in_waits else [WORKSPACE],
                       "idp_sub": user["sub"], "epoch": 0}
                self.users[row["id"]] = row
            if row["status"] != "active":
                return _redirect(f"/?auth_error=auth.account_{row['status']}", [gone])
            if self._expired(row) and not self.expired_may_sign_in and not self.expiry_is_a_one_off_sign_out:
                return _redirect("/?auth_error=auth.account_expired", [gone])
            return _redirect(tx["next"], [gone, self._session(row["id"], row["epoch"])])
        return _json(404, {"code": "not_found"})

    def _applications(self, method: str, path: str, query: dict[str, str], body: Any) -> tuple[int, list[tuple[str, str]], str]:
        """管理员：等待批准的申请（一页一页，按登录名），通过、拒绝（经"申请"那个函数）。"""
        idp = self.env.idp
        if not self.applications_function:
            return _json(404, {"code": "applications.not_supported"})
        if self.applications_unavailable:
            return _json(503, {"code": "applications.unavailable"})
        parts = path.split("/")[4:]
        if not parts and method == "GET":
            rows = [] if not self.lists_applications else sorted(
                ({"id": user["sub"], "username": user["login"], "contact_email": user["contact"], "applied_at": user["created"]} for user in idp.applications()
                 if query.get("q", "") in user["login"]), key=lambda row: row["username"])
            offset, limit = int(query.get("offset", 0)), int(query.get("limit", 50))
            return _json(200, {"items": rows[offset:offset + limit], "total": len(rows), "offset": offset, "limit": limit, "unclassified": [],
                               "groups": [], "registration": idp.switch()})
        if len(parts) != 2 or parts[1] not in ("approve", "reject") or method != "POST":
            return _json(404, {"code": "not_found"})
        user = idp.decide(parts[0], parts[1] == "approve")
        if user is None:
            return _json(404, {"code": "applications.not_found"})
        self.env.changes.append((f"applications.{parts[1]}", user["login"]))
        if parts[1] == "reject":
            return _json(200, {"ok": True, "rejected": True})
        # 通过是一个决定的两半：身份源里放行，控制台里一个已批准的成员（占位地址）
        row = {"id": _next("user-"), "username": user["login"], "email": f"{user['login']}@{REALM}.invalid", "role": self.approved_applicants_role, "status": "active",
               "workspaces": list(body.get("workspace_ids") or []), "idp_sub": user["sub"], "epoch": 0}
        self.users[row["id"]] = row
        return _json(200, self._out(row))

    def _users(self, method: str, path: str, query: dict[str, str], body: Any) -> tuple[int, list[tuple[str, str]], str]:
        if path == "/api/users/applications" or path.startswith("/api/users/applications/"):
            return self._applications(method, path, query, body)
        if path == "/api/users":
            q = query.get("q", "").lower()
            rows = [self._out(r) for r in self.users.values() if q in r["email"].lower() or q in r["username"]]
            offset, limit = int(query.get("offset", 0)), int(query.get("limit", 50))
            return _json(200, {"items": rows[offset:offset + limit], "total": len(rows)})
        row = self.users.get(urllib.parse.unquote(path.rsplit("/", 1)[-1]))
        if row is None:
            return _json(404, {"code": "users.not_found"})
        # 最后一个管理员账号不能被降级、停用、设成到期或删除（内置管理员不算数）
        only_admin = row["role"] == "admin" and row["status"] == "active" and self.guards_the_last_administrator and not [
            other for other in self.users.values() if other is not row and other["role"] == "admin" and other["status"] == "active"]
        removes = method == "DELETE" or (method == "PATCH" and (body.get("role") == "member" or body.get("status") in ("pending", "disabled") or "expires_at" in body))
        if only_admin and removes:
            return _json(409, {"code": "users.last_admin"})
        if method == "PATCH":
            if body.get("status") == "disabled" or (body.get("status") == "active" and row["status"] == "disabled"):
                row["epoch"] += 1
            row["status"] = body.get("status", row["status"])
            row["workspaces"] = body.get("workspace_ids", row["workspaces"])
            row["role"] = body.get("role", row["role"])
            if "agents.deploy" in (body.get("permissions") or {}):
                row["may_deploy"] = bool(body["permissions"]["agents.deploy"])
            # 到期只在控制台里：身份源不知道，它那边的账号和会话照旧
            if "expires_at" in body:
                row["expires_at"] = 1.0  # 测试只设过去的时间
                if self.expiry_is_a_one_off_sign_out:
                    row["epoch"] += 1
            if "extend_days" in body:
                row["expires_at"] = None
            self.env.changes.append(("users.patch", row["email"]))
            return _json(200, self._out(row))
        if method == "DELETE":
            # 两边一起删，否则都不删。身份源只删“经申请批准开出来的”账号（申请留下的联系方式还在）；
            # 运维开的、管理员组里的，它拒绝，控制台的账号也留着。身份源里已经没有这个账号：只删控制台的。
            held = next((u for u in self.env.idp.users.values() if u["sub"] == row.get("idp_sub")), None)
            if held is not None and self.delete_reaches_the_provider:
                if "contact" not in held or "Admin" in held["groups"]:
                    return _json(409, {"code": "users.identity_kept", "message": "The identity provider keeps this account."})
                del self.env.idp.users[held["key"]]
                self.env.idp.sessions = {cookie: who for cookie, who in self.env.idp.sessions.items() if who != held["key"]}
            del self.users[row["id"]]
            self.credentials = {key: c for key, c in self.credentials.items() if c["owner"] != row["id"]}
            self.env.changes.append(("users.delete", row["email"]))
            return _json(200, {"deleted": True})
        return _json(405, {})

    def _v1(self, method: str, path: str, headers: dict[str, str], body: Any) -> tuple[int, list[tuple[str, str]], str]:
        """公开接口：程序一侧的配对，和带着访问凭证（``Authorization: Bearer``）的调用。"""
        if path == "/v1/auth/pairings" and method == "POST":
            device = f"lpdc_{_next('device')}{'0' * 24}"
            letters = "".join("BCDFGHJKLM"[int(digit)] for digit in f"{next(_ids):08d}")  # 八个字母，像产品发的那样
            code = f"{letters[:4]}-{letters[4:]}"
            self.pairings[device] = {"user_code": code, "name": (body or {}).get("client_name") or "unnamed program", "status": "pending", "owner": None, "epoch": 0}
            page = f"{CONSOLE}/v2/api-access?view=pair"
            return _json(200, {"device_code": device, "user_code": code, "verification_uri": page, "verification_uri_complete": f"{page}&code={code}",
                               "expires_in": 600, "interval": 3})
        if path == "/v1/auth/pairings/token" and method == "POST":
            pairing = self.pairings.get((body or {}).get("device_code", ""))
            if pairing is None:
                return _json(404, {"code": "pairing.not_found"})
            if pairing["status"] != "approved":
                return _json(202, {"status": "pending", "interval": 3})
            row = self.users.get(pairing["owner"])
            if row is None or row["status"] != "active" or row["epoch"] != pairing["epoch"]:
                del self.pairings[body["device_code"]]
                return _json(410, {"code": "pairing.denied"})
            if self.credential_is_handed_over_once:
                del self.pairings[body["device_code"]]
            credential = {"id": _next("cred-"), "name": pairing["name"], "value": f"lpat_{_next('c')}{'0' * 32}", "owner": row["id"], "epoch": row["epoch"]}
            self.credentials[credential["id"]] = credential
            self.env.changes.append(("credentials.issue", credential["name"]))
            return _json(200, {"access_token": credential["value"], "token_type": "Bearer", "expires_in": 604800, "idle_seconds": 259200,
                               "username": row["username"], "workspace_id": WORKSPACE, "credential_id": credential["id"]})
        bearer = headers.get("Authorization", "")
        value = bearer.removeprefix("Bearer ") if bearer.startswith("Bearer ") else ""
        owner = self._owner_of_the_credential(value) if value else None
        if owner is None and value and self.v1_accepts_session_values and self._identity({"launchpad_session": value}) is not None:
            return _json(200, {"agents": []})
        if owner is None:
            return _json(401, {"code": "auth.invalid_token" if value else "auth.missing_token"})
        if path == "/v1/agents":
            return _json(200, {"agents": []})
        if path == "/v1/me":
            return _json(200, {"kind": "user", "username": owner["username"], "workspace_id": WORKSPACE})
        return _json(404, {"code": "not_found"})

    def _pairing_of(self, user_code: str) -> tuple[str, dict[str, Any]] | None:
        return next(((device, p) for device, p in self.pairings.items() if p["user_code"] == user_code and p["status"] == "pending"), None)

    def _api_access(self, method: str, path: str, query: dict[str, str], cookies: dict[str, str], identity: dict[str, Any] | None,
                    body: Any) -> tuple[int, list[tuple[str, str]], str]:
        """控制台一侧：凭证的列表和作废，凭用户码看一次配对、确认它（确认要去身份源重输密码）。"""
        if identity is None:
            return _json(401, {"code": "auth.required"})
        if path == "/api/auth/api-credentials" and method == "GET":
            everyone = query.get("everyone") == "true" and (identity.get("admin") or identity.get("role") == "admin")
            mine = lambda c: everyone or not self.credentials_are_private or c["owner"] == identity.get("id")  # noqa: E731
            rows = [{"id": c["id"], "name": c["name"], "user_id": c["owner"]} for c in self.credentials.values() if mine(c)]
            return _json(200, {"credentials": rows, "available": not identity.get("admin")})
        if path == "/api/auth/api-credentials" and method == "DELETE":
            gone = [key for key, c in self.credentials.items() if c["owner"] == identity.get("id")]
            for key in gone:
                del self.credentials[key]
            return _json(200, {"deleted": len(gone)})
        if path.startswith("/api/auth/api-credentials/") and method == "DELETE":
            found = self.credentials.get(path.rsplit("/", 1)[-1])
            may = found is not None and (identity.get("admin") or identity.get("role") == "admin" or not self.credentials_are_private
                                         or found["owner"] == identity.get("id"))
            if not may:
                return _json(404, {"code": "api_access.not_found"})
            assert found is not None
            del self.credentials[found["id"]]
            self.env.changes.append(("credentials.revoke", found["name"]))
            return _json(200, {"deleted": True})
        if identity.get("admin"):
            return _json(409, {"code": "api_access.no_identity"})
        parts = path.split("/")  # /api/auth/pairings/<code>[/approve]
        found = self._pairing_of(urllib.parse.unquote(parts[4])) if len(parts) >= 5 and parts[3] == "pairings" else None
        if found is None:
            return _json(404, {"code": "pairing.not_found"})
        device, pairing = found
        if method == "GET" and len(parts) == 5:
            return _json(200, {"user_code": pairing["user_code"], "client_name": pairing["name"], "client_host": None,
                               "requested_at": "2026-12-01T10:00:00+08:00", "credential_ttl_seconds": 604800})
        if method == "POST" and parts[-1] == "approve":
            key, verifier = _next("lpconfirm-"), _next("verifier-") * 4
            self.confirmations[key] = {"verifier": verifier, "state": _next("state-"), "device": device, "user": identity["id"]}
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            request = {"response_type": "code", "client_id": "launchpad-web", "redirect_uri": f"{CONSOLE}/api/auth/oidc/callback",
                       "scope": "openid email profile", "state": self.confirmations[key]["state"], "code_challenge": challenge,
                       "code_challenge_method": "S256", "max_age": "0" if self.confirmation_asks_for_the_password else "28800"}
            if self.confirmation_asks_for_the_password:
                request["prompt"] = "login"
            cookie = ("Set-Cookie", f"launchpad_api_confirm={key}; Max-Age=600; Path=/api/auth; HttpOnly; Secure; SameSite=lax")
            return _json(200, {"redirect": f"{self.sso_issuer}/protocol/openid-connect/auth?{urllib.parse.urlencode(request)}"}, [cookie])
        return _json(405, {})

    def _confirmed(self, query: dict[str, str], cookies: dict[str, str], identity: dict[str, Any] | None) -> tuple[int, list[tuple[str, str]], str] | None:
        """身份源把人送回来：如果这是一次确认（不是登录），在这里了结。不是就返回 ``None``。"""
        confirmation = self.confirmations.get(cookies.get("launchpad_api_confirm", ""))
        if confirmation is None or confirmation["state"] != query.get("state"):
            return None
        del self.confirmations[cookies["launchpad_api_confirm"]]
        gone = ("Set-Cookie", "launchpad_api_confirm=; Max-Age=0; Path=/api/auth")
        back = lambda outcome: _redirect(f"/v2/api-access?view=pair&{outcome}", [gone])  # noqa: E731
        if identity is None or identity.get("id") != confirmation["user"]:
            return back("error=api_access.session_changed")
        user = self.env.idp.redeem(query.get("code", ""), "launchpad-web", f"{CONSOLE}/api/auth/oidc/callback", confirmation["verifier"])
        if user is None or user["sub"] != identity["idp_sub"]:
            return back("error=api_access.other_account")
        if self.confirmation_needs_a_new_authentication and not self.env.idp.redeemed_fresh:
            return back("error=api_access.password_not_entered")
        pairing = self.pairings.get(confirmation["device"])
        if pairing is None or pairing["status"] != "pending":
            return back("error=pairing.expired")
        pairing.update(status="approved", owner=identity["id"], epoch=identity["epoch"])
        return back("confirmed=1")

    def _models(self, method: str, path: str, body: Any) -> tuple[int, list[tuple[str, str]], str]:
        rest = [part for part in path[len("/api/settings/model-providers"):].split("/") if part]
        if not rest:
            if method == "GET":
                return _json(200, {"catalog_version": 1, "providers": list(self.providers.values()), "models": list(self.models.values()),
                                   "workspaces": [], "warnings": []})
            provider = {"id": _next("mp_"), "name": body["name"], "kind": body["kind"], "label": body["label"], "base_url": body["base_url"],
                        "credential_provider": f"launchpad-{body['name']}-v3", "credential_ssm_parameter": body["credential_ssm_parameter"],
                        "enabled": True, "scope": body.get("scope", "workspace"), "configured": False}
            self.providers[provider["id"]] = provider
            self.env.changes.append(("model_providers.create", provider["name"]))
            return _json(201, provider)
        provider = self.providers.get(rest[0])
        if provider is None:
            return _json(404, {"code": "model_provider.not_found"})
        if rest[1:] == ["credential"]:
            if not self.parameter_holds_key:
                return _json(409, {"code": "model_providers.credential_missing"})
            now = self.env.key_parameter_versions.get(provider["credential_ssm_parameter"], 1)
            rotated = provider["configured"] and (self.registered_key_is_stale or provider.get("key_version") != now)
            provider["configured"], self.registered_key_is_stale = True, False
            provider["key_version"] = now if self.registers_the_current_key else provider.get("key_version")
            self.env.changes.append(("model_providers.credential", provider["name"]))
            return _json(200, {"configured": True, "created": not rotated, "rotated": rotated, "workspaces_updated": 1, "key_version": provider["key_version"]})
        if rest[1:] == ["probe"]:
            ok = self.provider_probe == "ok" and not self.registered_key_is_stale
            state = self.provider_probe if not self.registered_key_is_stale else "failed"
            return _json(200, {"state": state, "latency_ms": 120, "models_seen": [MODEL] if ok else [], "error": None if ok else "auth_failed: HTTP 401"})
        if rest[1:] == ["models"] and method == "POST":
            if self.model_exists is not True:
                return _json(422, {"code": "model.probe_failed"})
            model = {"id": _next("md_"), "provider_id": provider["id"], "provider": provider["name"], "api_model_name": body["api_model_name"],
                     "model_id": f"{provider['name']}/{body['api_model_name']}", "enabled": True, "tools": self.model_tools}
            self.models[model["id"]] = model
            self.env.changes.append(("models.create", model["model_id"]))
            return _json(201, model)
        if len(rest) == 4 and rest[1] == "models" and rest[3] == "probe":
            findings = {"exists": self.model_exists, "tools": self.model_tools, "streaming": True}
            errors = {} if self.model_exists else {"exists": "model_missing: HTTP 404"}
            return _json(200, {"findings": findings, "diff": {}, "errors": errors, "latency_ms": 900, "applied": False})
        return _json(404, {})

    def _answer(self, agent: dict[str, Any], body: dict[str, Any], identity: dict[str, Any], listed: bool = False) -> tuple[str, str]:
        """这一问的回答和对话编号。挂了 COA 目标的去问假的专用服务（``tool_answers`` 关掉时工具够不着）。
        ``listed``：走的是对话页那条路，记进对话；同步的 /invoke 记不记看 ``invoke_is_recorded``。"""
        prompt = str(body.get("prompt") or "")
        session_id = body.get("session_id") or _next("chat-") + "0" * 28
        chat = self.chats.setdefault(session_id, {"agent": agent["id"], "owner": identity.get("id"), "facts": [], "polls": 0,
                                                  "listed": listed or self.invoke_is_recorded})
        tools = [tool.get("name") for tool in agent["spec"].get("tools") or []]
        chat.setdefault("said", []).append(prompt)
        text = self.agent_text
        if "favourite colour is" in prompt:
            chat["facts"].append(prompt.split("favourite colour is ")[1].split(".")[0])
            text = "Noted."
        elif "favourite colour" in prompt:
            text = (chat["facts"][-1] if chat["facts"] and self.memory_recalls and agent["spec"].get("memory", {}).get("short_term") else "I do not know.")
        elif "coa" in tools and not self.tool_answers:
            text = "I cannot reach the data."
        elif "coa" in tools:
            tool = "list_metrics" if "metrics" in prompt else "query"
            # Agent 调 COA 的工具时带的是提问的人的令牌：谁问的，专用服务就按谁的授权答
            arguments = {} if tool == "list_metrics" else {"query": prompt}
            answer = self.env.tool_for(identity, f"coa___{tool}", arguments)
            text = answer["content"][0]["text"]
            # 1.0.11 起，没带数据域 ID 的调用回一份可选的清单：模型照着带上 ID 再调一次
            chosen = _chosen_namespace(text)
            if chosen is not None:
                answer = self.env.tool_for(identity, f"coa___{tool}", {**arguments, "namespaceId": chosen})
                text = answer["content"][0]["text"]
        return text, session_id

    def _chats(self, path: str, query: dict[str, str], identity: dict[str, Any], is_admin: bool) -> tuple[int, list[tuple[str, str]], str]:
        mine = lambda chat: is_admin or not self.sessions_are_private or chat["owner"] == identity.get("id")  # noqa: E731
        listed = {sid: chat for sid, chat in self.chats.items() if chat.get("listed")}
        if path.startswith("/api/traces/"):
            chat = listed.get(path.rsplit("/", 1)[-1])
            if chat is None or not mine(chat):
                return _json(404, {"code": "trace.not_found"})
            chat["polls"] += 1
            ready = self.trace_polls is not None and chat["polls"] > self.trace_polls
            # 跨度陆续到：工具的先到，模型和运行时的晚几次查询才到（或者，缺陷：这个模型的调用没有被认成模型活动）
            late = self.trace_model_spans_after is None or chat["polls"] <= (self.trace_polls or 0) + self.trace_model_spans_after
            kinds = ("other", "tool", "tool", "other") if late else ("runtime", "model", "tool", "model")
            spans = [{"category": c, "name": c, "start_ms": 0, "duration_ms": 5, "trace_id": self._trace_id(path.rsplit("/", 1)[-1])} for c in kinds] if ready else []
            return _json(200, {"span_count": len(spans), "log_group": "aws/spans", "spans": spans})
        agent_id = path.split("/")[3]
        if path.endswith("/sessions"):
            return _json(200, {"sessions": [{"session_id": sid} for sid, chat in listed.items() if chat["agent"] == agent_id and mine(chat)]})
        chat = listed.get(query.get("session_id", ""))
        if chat is None or not mine(chat):
            return _json(404, {"code": "chat.session_not_found"})
        return _json(200, {"messages": [{"role": "user", "text": "…"}], "live_turn": None})

    @staticmethod
    def _trace_id(session_id: str) -> str:
        return hashlib.md5(session_id.encode(), usedforsecurity=False).hexdigest()

    def _observability(self, path: str, query: dict[str, str], identity: dict[str, Any], is_admin: bool) -> tuple[int, list[tuple[str, str]], str]:
        """可观测页的读接口。产品里（工作区共享还是隔离都一样）：没有“部署”或“评估运行”权限的成员一律 403；

        有权限的成员只读得到自己开的对话，别人的一律 404、列表里没有；管理员都读得到。缺陷开关打开时：谁都进得来，谁的对话都读得到。"""
        if not is_admin and not self.observability_shows_others_conversations and not self._may_build(identity):
            return _json(403, {"code": "auth.permission_required", "detail": {"permission": "agents.deploy", "any_of": ["agents.deploy", "eval.run"]}})
        sees = lambda chat: is_admin or chat["owner"] == identity.get("id") or self.observability_shows_others_conversations  # noqa: E731
        listed = {sid: chat for sid, chat in self.chats.items() if chat.get("listed") and sees(chat)}
        rest = path[len("/api/observability/"):].split("/")
        row = lambda sid: {"session_id": sid, "trace_id": self._trace_id(sid), "agent": listed[sid]["agent"], "status": "ok"}  # noqa: E731
        if rest == ["traces"]:
            rows = [row(sid) for sid in listed if query.get("session", "") in sid]
            return _json(200, {"traces": rows, "count": len(rows)})
        said = lambda sid: [{"role": "user", "text": text} for text in listed[sid].get("said", [])]  # noqa: E731
        if rest[0] == "traces":
            sid = next((sid for sid in listed if self._trace_id(sid) == rest[1]), None)
            return _json(200, {**row(sid), "spans": [], "messages": said(sid)}) if sid else _json(404, {"code": "observability.trace_not_found"})
        if rest[0] == "sessions" and len(rest) > 1 and rest[1] in listed:
            return _json(200, {"session_id": rest[1], "turns": said(rest[1])} if rest[2:] == ["transcript"] else {**row(rest[1]), "traces": [row(rest[1])]})
        return _json(404, {"code": "observability.session_not_found"})

    def _agents(self, method: str, path: str, body: Any, identity: dict[str, Any]) -> tuple[int, list[tuple[str, str]], str]:
        if path.startswith("/api/jobs/"):
            job = self.jobs.get(path.rsplit("/", 1)[-1])
            return _json(200, job) if job else _json(404, {"code": "job.not_found"})
        rest = [part for part in path[len("/api/agents"):].split("/") if part]
        live = [a for a in self.agents.values() if a["status"] != "deleted"]
        if not rest:
            if method == "GET":
                return _json(200, {"agents": live})
            # 内置管理员的身份是 {"admin": True}，成员的身份就是用户表里的那一行
            if self.building_is_gated and not identity.get("admin") and not self._may_build(identity):
                return _json(403, {"code": "auth.permission_required", "detail": {"permission": "agents.deploy"}})
            if not isinstance(body, dict) or "name" not in body:
                return _json(422, {"code": "validation_error"})
            if not any(m["model_id"] == body.get("model_id") for m in self.models.values()):
                return _json(422, {"code": "agent.model_not_allowed"})
            for tool in body.get("tools") or []:  # 网关工具要带这个工作区的网关号（控制台的向导从注册中心的可挂载记录里取）
                if tool.get("type") == "gateway" and (tool.get("config") or {}).get("gateway_id") != self.platform_gateway:
                    return _json(422, {"code": "agent.gateway_tool_unbound"})
            if any(a["name"] == body["name"] for a in live):
                return _json(409, {"code": "agent.name_exists"})
            agent = {"id": _next("agent-"), "name": body["name"], "method": body["method"], "status": "deploying", "error": None,
                     "spec": body, "polls": self.deploy_polls}
            job = {"id": _next("job-"), "status": "running", "error": None, "events": [{"stage": "generate", "status": "succeeded"}]}
            self.agents[agent["id"]], self.jobs[job["id"]] = agent, job
            self.env.changes.append(("agents.create", agent["name"]))
            return _json(202, {"agent": {key: agent[key] for key in ("id", "name", "status")}, "job_id": job["id"], "deployment_id": "d1"})
        agent = self.agents.get(rest[0])
        if agent is None or agent["status"] == "deleted":
            return _json(404, {"code": "agent.not_found"})
        if rest[1:] == ["invoke"]:
            if agent["status"] != "active":
                return _json(409, {"code": "agent.not_active"})
            text, session_id = self._answer(agent, body, identity)
            return _json(200, {"text": text, "session_id": session_id, "latency_ms": 2100})
        if method == "DELETE":
            if self.delete_removes:
                agent["status"] = "deleted"
                self.env.changes.append(("agents.delete", agent["name"]))
            if self.admin_signed_out_elsewhere_during_delete:
                self.admin_epoch += 1
            if not self.delete_answers:
                raise HttpError(f"DELETE {path}: TimeoutError: The read operation timed out")
            return _json(200, {"deleted": True, "agent_id": agent["id"]})
        if agent["status"] == "deploying":
            if self.admin_signed_out_elsewhere_during_deploy and not agent.get("signed_out"):
                agent["signed_out"] = True
                self.admin_epoch += 1  # 这一次的应答已经在路上；下一次轮询起旧会话就是 401
            agent["polls"] -= 1
            if agent["polls"] <= 0:
                agent["status"] = self.deploy_outcome
                agent["error"] = None if self.deploy_outcome == "active" else "deploy: CodeBuild failed"
        return _json(200, {key: agent[key] for key in ("id", "name", "status", "error")})


# ---- 假的 AWS ------------------------------------------------------------------------------


class Ssm:
    def __init__(self, env: Env) -> None:
        self.env = env

    def get_parameter(self, Name: str, WithDecryption: bool) -> dict[str, Any]:  # noqa: N803 - boto3 的参数名
        self.env.aws.append(("ssm:GetParameter", Name))
        if Name != PARAMETER or not WithDecryption:
            raise RuntimeError(f"ParameterNotFound: {Name}")
        return {"Parameter": {"Value": self.env.parameter_value}}

    def describe_parameters(self, ParameterFilters: list[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
        [name] = ParameterFilters[0]["Values"]
        self.env.aws.append(("ssm:DescribeParameters", name))
        version = self.env.key_parameter_versions.get(name)
        return {"Parameters": [{"Name": name, "Type": "SecureString", "Version": version}] if version else []}


class Secrets:
    def __init__(self, env: Env) -> None:
        self.env = env

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("secretsmanager:GetSecretValue", SecretId))
        if SecretId not in self.env.idp.secrets:
            raise RuntimeError(f"ResourceNotFoundException: {SecretId}")
        return {"SecretString": self.env.idp.secrets[SecretId]}


class Lambda:
    """管理函数：用户的动作归假的身份源，服务身份的动作归接线工具的假环境。"""

    def __init__(self, env: Env) -> None:
        self.env = env
        self.service = wiring_fakes.Lambda(env.wiring)

    def invoke(self, FunctionName: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
        event = json.loads(Payload)
        self.env.aws.append(("lambda:Invoke", f"{FunctionName} {event.get('action')}"))
        if FunctionName == APPLICATIONS_FUNCTION:  # 窄函数：这里只让它做定时的那次检查
            if event != {"action": "check-applications"}:
                error = {"errorMessage": "this function answers list-, approve-, reject- and check-applications and delete-approved-account only",
                         "errorType": "ValueError"}
                return {"FunctionError": "Unhandled", "Payload": io.BytesIO(json.dumps(error).encode())}
            return {"Payload": io.BytesIO(json.dumps(self.env.idp.check()).encode())}
        assert FunctionName == INIT_FUNCTION, FunctionName
        if not event["action"].endswith("-user"):
            return self.service.invoke(FunctionName=FunctionName, Payload=Payload)
        if event["action"] in self.env.failing_actions:
            error = {"errorMessage": "Keycloak answered 503", "errorType": "RuntimeError"}
            return {"FunctionError": "Unhandled", "Payload": io.BytesIO(json.dumps(error).encode())}
        self.env.changes.append((event["action"], event.get("email") or event["username"]))
        return {"Payload": io.BytesIO(json.dumps(self.env.idp.action(event)).encode())}


class FakeClientError(Exception):
    """boto3 的 ClientError 的样子：``response["Error"]["Code"]``。"""

    def __init__(self, code: str) -> None:
        super().__init__(f"An error occurred ({code}) when calling the operation")
        self.response = {"Error": {"Code": code}}


class DataStores:
    """COA 的栈里带数据的资源，和读它们备份设置的四个只读客户端（cloudformation、dynamodb、rds、neptune）。"""

    def __init__(self, env: Env) -> None:
        self.env = env
        self.stacks = {
            "coa3-v3-identity": [("AWS::RDS::DBInstance", "coa3-v3-idp-db"), ("AWS::SecretsManager::Secret", "coa3-v3-idp/bootstrap")],
            "coa3-v3-storage": [("AWS::Neptune::DBCluster", "coa3-v3-graph"), ("AWS::S3::Bucket", "coa3-v3-data")],
            "coa3-v3-authnz": [("AWS::DynamoDB::Table", "coa3-v3-grants"), ("AWS::DynamoDB::Table", "coa3-v3-roles")],
            "coa3-v3-mcp": [("AWS::DynamoDB::Table", "coa3-v3-mcp-service-calls")],
            "coa-dev-authnz": [("AWS::DynamoDB::Table", "coa-dev-grants")],  # 冻结环境的：不该被读到
            "coa3-t1-authnz": [("AWS::DynamoDB::Table", "coa3-t1-grants")],  # 同一个前缀的另一套环境：也不该被读到
            "launchpad-base-v3": [("AWS::DynamoDB::Table", "launchpad-something-v3")],
        }
        self.pitr = {"coa3-v3-grants": "ENABLED", "coa3-v3-roles": "ENABLED", "coa3-v3-mcp-service-calls": "ENABLED"}
        self.retention = {"coa3-v3-idp-db": 7, "coa3-v3-graph": 7}
        self.lag_minutes = {"coa3-v3-idp-db": 5, "coa3-v3-graph": 5, "coa3-v3-grants": 5, "coa3-v3-roles": 5, "coa3-v3-mcp-service-calls": 5}
        self.page_size = 2
        self.unprotected_stacks: set[str] = set()
        self.host_resources = [("AWS::EC2::Instance", "i-0123456789abcdef0"), ("AWS::IAM::Role", "launchpad-host-role-v3")]
        self.instance_protected = True
        self.volumes = [("/dev/sda1", True), ("/dev/sdf", False)]  # （设备名，随实例删除吗）
        self.addresses = {"203.0.113.20": "eipassoc-console", "203.0.113.10": "eipassoc-entry"}  # 地址 → 关联
        self.log_retention = {wiring_fakes.IDS.runtime_log_group: 90, "aws/spans": 30, "/aws/bedrock-agentcore/runtimes/someone-elses-DEFAULT": None}
        self.identity_template = {"Resources": {
            "IdpDatabase": {"Type": "AWS::RDS::DBInstance", "DeletionPolicy": "Snapshot"},
            "BootstrapSecret": {"Type": "AWS::SecretsManager::Secret", "DeletionPolicy": "Retain"},
            "LoginSecret": {"Type": "AWS::SecretsManager::Secret", "DeletionPolicy": "Retain"},
            "InitFunction": {"Type": "AWS::Lambda::Function"},
        }}
        self.ingress = [{"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}], "Ipv6Ranges": []},
                        {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "IpRanges": [{"CidrIp": "198.51.100.7/32"}], "Ipv6Ranges": []}]
        self.attached_policies = ["AmazonSSMManagedInstanceCore", "launchpad-host-v3"]

    def client(self, service: str) -> Any:
        self.env.aws.append(("client", service))
        if service == "bedrock-agentcore-control":  # 分阶段验收的第一步：只按名字认网关
            return wiring_fakes.Control(self.env.wiring)
        assert service in ("cloudformation", "dynamodb", "rds", "neptune", "ec2", "logs", "iam"), service
        return self

    def _restorable(self, name: str) -> Any:
        import datetime

        lag = self.lag_minutes.get(name)
        return None if lag is None else self.env.clock.now() - datetime.timedelta(minutes=lag)

    def describe_stacks(self, NextToken: str | None = None, StackName: str | None = None) -> dict[str, Any]:  # noqa: N803 - boto3 的参数名
        if StackName is not None:
            self.env.aws.append(("cloudformation:DescribeStacks", StackName))
            known = StackName == HOST_STACK or StackName.startswith("coa3-v3-")
            return {"Stacks": [{"StackName": StackName, "EnableTerminationProtection": StackName not in self.unprotected_stacks}] if known else []}
        names = sorted(self.stacks)
        start = int(NextToken or 0)
        page = {"Stacks": [{"StackName": name, "StackStatus": "CREATE_COMPLETE"} for name in names[start:start + self.page_size]]}
        return page | ({"NextToken": str(start + self.page_size)} if start + self.page_size < len(names) else {})

    def list_stack_resources(self, StackName: str, NextToken: str | None = None) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("cloudformation:ListStackResources", StackName))
        if StackName == HOST_STACK:
            return {"StackResourceSummaries": [{"ResourceType": kind, "PhysicalResourceId": name, "ResourceStatus": "CREATE_COMPLETE"}
                                               for kind, name in self.host_resources]}
        rows = [{"ResourceType": kind, "PhysicalResourceId": name, "ResourceStatus": "CREATE_COMPLETE", "LogicalResourceId": f"L{index}"}
                for index, (kind, name) in enumerate(self.stacks[StackName])]
        return {"StackResourceSummaries": rows}

    def describe_continuous_backups(self, TableName: str) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("dynamodb:DescribeContinuousBackups", TableName))
        recovery = {"PointInTimeRecoveryStatus": self.pitr.get(TableName, "DISABLED"), "LatestRestorableDateTime": self._restorable(TableName)}
        return {"ContinuousBackupsDescription": {"ContinuousBackupsStatus": "ENABLED", "PointInTimeRecoveryDescription": recovery}}

    def _rows(self, name: str) -> list[dict[str, Any]]:
        if name not in self.retention:
            return []
        return [{"BackupRetentionPeriod": self.retention[name], "LatestRestorableTime": self._restorable(name), "DeletionProtection": True}]

    def describe_db_instances(self, DBInstanceIdentifier: str) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("rds:DescribeDBInstances", DBInstanceIdentifier))
        return {"DBInstances": self._rows(DBInstanceIdentifier)}

    def describe_db_clusters(self, DBClusterIdentifier: str) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("neptune:DescribeDBClusters", DBClusterIdentifier))
        return {"DBClusters": self._rows(DBClusterIdentifier)}

    def get_template(self, StackName: str, TemplateStage: str) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("cloudformation:GetTemplate", StackName))
        assert StackName == "coa3-v3-identity", StackName
        return {"TemplateBody": self.identity_template}

    def describe_instance_attribute(self, InstanceId: str, Attribute: str) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("ec2:DescribeInstanceAttribute", InstanceId))
        return {"DisableApiTermination": {"Value": self.instance_protected}}

    def describe_instances(self, InstanceIds: list[str]) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("ec2:DescribeInstances", InstanceIds[0]))
        mappings = [{"DeviceName": name, "Ebs": {"DeleteOnTermination": deleted}} for name, deleted in self.volumes]
        instance = {"RootDeviceName": "/dev/sda1", "BlockDeviceMappings": mappings, "SecurityGroups": [{"GroupId": "sg-host"}],
                    "IamInstanceProfile": {"Arn": "arn:aws-cn:iam::000000000000:instance-profile/launchpad-host-profile-v3"}}
        return {"Reservations": [{"Instances": [instance]}]}

    def describe_addresses(self, Filters: list[dict[str, Any]]) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("ec2:DescribeAddresses", ",".join(Filters[0]["Values"])))
        return {"Addresses": [{"PublicIp": address, **({"AssociationId": assoc} if assoc else {})}
                              for address, assoc in self.addresses.items() if address in Filters[0]["Values"]]}

    def describe_security_groups(self, GroupIds: list[str]) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("ec2:DescribeSecurityGroups", ",".join(GroupIds)))
        return {"SecurityGroups": [{"GroupId": GroupIds[0], "IpPermissions": self.ingress}]}

    def describe_log_groups(self, logGroupNamePrefix: str) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("logs:DescribeLogGroups", logGroupNamePrefix))
        return {"logGroups": [{"logGroupName": name, **({"retentionInDays": days} if days else {})}
                              for name, days in self.log_retention.items() if name.startswith(logGroupNamePrefix)]}

    def filter_log_events(self, **kwargs: Any) -> dict[str, Any]:
        self.env.aws.append(("logs:FilterLogEvents", kwargs["logGroupName"]))
        assert kwargs["logGroupName"] == wiring_fakes.IDS.runtime_log_group and kwargs["filterPattern"] == '"mcp_service_call"', kwargs
        if not self.env.audit_lines_arrive:
            return {"events": []}
        return {"events": [event for event in self.env.wiring.audit if event["timestamp"] >= kwargs["startTime"]]}

    def get_instance_profile(self, InstanceProfileName: str) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("iam:GetInstanceProfile", InstanceProfileName))
        return {"InstanceProfile": {"Roles": [{"RoleName": "launchpad-host-role-v3"}]}}

    def list_attached_role_policies(self, RoleName: str) -> dict[str, Any]:  # noqa: N803
        self.env.aws.append(("iam:ListAttachedRolePolicies", RoleName))
        return {"AttachedPolicies": [{"PolicyName": name} for name in self.attached_policies]}


# ---- 整个环境 ------------------------------------------------------------------------------


class Env:
    def __init__(self) -> None:
        self.wiring = wiring_fakes.World()
        # 部署和升级都会挂上拦截器：没挂的网关上谁也读不了数（验收的 27 项在那里先停下）
        self.wiring.interceptor_attached = True
        self.wiring.add_target()
        self.wiring.granted = True  # 给服务主体的授权：专用服务不看它
        self.wiring.console_url, self.wiring.issuer = CONSOLE, ISSUER
        self.clock = self.wiring.clock
        self.requests: list[tuple[str, str]] = []  # 发到控制台和入口的每个请求：（方法，去掉查询串的地址）
        self.sent: list[tuple[str, dict[str, str]]] = []  # （地址，请求头）
        self.aws: list[tuple[str, str]] = []
        self.changes: list[tuple[str, str]] = []
        self.failing_actions: set[str] = set()
        self.unreachable: set[str] = set()
        self.parameter_value = CONSOLE_PASSWORD  # 密码参数里存的值
        self.key_parameter_versions = {f"launchpad-{PROVIDER}-v3-api-key": 1}  # 模型网关密钥的参数现在的版本号
        self.granted_users: set[str] = set()  # 在 COA 里有命名空间授权的人（管理员组的不用列）
        # 缺陷：没有任何授权的人也调得通（只要登录就放行）
        self.system_health_open_to_everyone = False
        self.roles_open_to_everyone = False
        self.namespace_list_open_to_everyone = False
        self.own_grants_closed = False  # 缺陷：读自己的授权也被拒，分不清"没有授权"和"出错了"
        self.entry_trusts = ""  # 缺陷：入口直接认 "cookie"（控制台的会话）、"bearer"（随便什么令牌）或 "anyone"
        # 最终用户身份。开关：产品缺陷，或者两侧只升级了一侧
        self.console_carries_the_user = True  # False：后端这一次没带用户令牌（换不出来、携带开关没开、拦截器把键删了）
        self.coa_reads_the_user_token = True  # False：专用服务还是旧的，两个键被忽略，照服务身份做
        self.ungranted_user_falls_back = False  # 缺陷：用户没有授权时降为服务身份
        self.audit_names_the_user = True  # False：按用户做了，审计行却没记是谁
        self.audit_subject: str | None = None  # 缺陷：审计行里的 sub 是别人的
        self.audit_identity_of_a_user = "user"  # 缺陷：记了是谁，identity 却写成 service
        self.audit_principal = PRINCIPAL  # 缺陷：审计行的 principal 不再是服务主体
        self.refusal_carries_the_code = True
        self.audit_gives_the_reason = True  # False：没带令牌的那一行不写原因
        self.audit_lines_arrive = True  # False：日志组里查不到审计行
        self.audit_omits_the_subject = False  # 缺陷：记了邮箱，没记 sub
        self.audit_namespace = NAMESPACE  # 缺陷：审计行的数据域不是固定的那个
        self.audit_outcome_of_a_refusal = "refused"  # 缺陷：拒绝被记成 error（拒绝数的指标就不计它）
        self.user_refusal_reason = "no_grant"  # 别的原因：用户不是因为没有授权被拒的（比如令牌过期）
        self.audit_identity_of_the_service = "service"
        self.service_line_names_a_stale_user = False  # 缺陷：没带令牌的那一行记着上一次调用的用户
        self.coa_answers_without_a_user = False  # 缺陷：没带用户令牌的调用按服务身份执行
        self.hub_states_for_the_builtin_admin = "builtin_admin"  # 后端在主体令牌里为内置管理员说的原因（挂着拦截器时）
        self.user_sees: str | None = None  # 按用户做时返回的内容（None：与服务身份看到的相同）
        self.namespaces = [{"namespaceId": NAMESPACE, "name": "retail", "status": "ACTIVE", "language": "en"}]
        self.sources = {NAMESPACE: [{"sourceId": "src-1", "namespaceId": NAMESPACE, "name": "glue", "sourceType": "GLUE"}]}
        self.idp = Idp(self)
        self.console = Console(self)
        self.stores = DataStores(self)

    # -- COA 的接口（经控制台地址转发过来） --

    def coa_api(self, path: str, email: str | None) -> tuple[int, list[tuple[str, str]], str]:
        """COA 的入口看到的：控制台后端替这位用户加的令牌（这里用用户的邮箱代表；``None`` 是一枚它不认的令牌）。"""
        if email is None:
            return _json(401, {"message": "Unauthorized"})
        user = self.idp.users.get(email) or {}
        administrator = "Admin" in user.get("groups", [])
        granted = administrator or email in self.granted_users
        refused = _json(403, {"message": "Forbidden"})
        if path == "/principals/me/grants":  # 唯一对每个已登录主体都放行的接口
            if self.own_grants_closed:
                return refused
            return _json(200, {"grants": [{"grantId": "grant-1", "resourceId": NAMESPACE, "roleId": "analyst"}] if granted else []})
        if path == "/namespaces":
            if granted:
                return _json(200, {"namespaces": self.namespaces})
            return _json(200, {"namespaces": []}) if self.namespace_list_open_to_everyone else refused
        if path == "/grants":
            return _json(200, {"items": []}) if administrator else refused
        if path == "/roles":
            return _json(200, {"items": []}) if granted or self.roles_open_to_everyone else refused
        if path == "/system-health":
            return _json(200, {"status": "ok"}) if granted or self.system_health_open_to_everyone else refused
        parts = path.strip("/").split("/")
        found = next((n for n in self.namespaces if n["namespaceId"] == parts[1]), None) if len(parts) > 1 else None
        if found is None:
            return _json(404, {"message": "not found"})
        if not granted:
            return _json(403, {"message": "Forbidden"})
        if len(parts) == 2:
            return _json(200, {"namespace": found})
        if parts[2:] == ["sources"]:
            return _json(200, {"sources": self.sources.get(found["namespaceId"], [])})
        if parts[2:] == ["grants"]:
            return _json(200, {"grants": []})
        return _json(404, {"message": "not found"})

    # -- 控制台"试调一个工具"调 COA 的工具：后端按登录的人带不带令牌，专用服务按它验出的身份做 --

    def unsealed(self, identity: dict[str, Any]) -> str | None:
        """网关上挂着拦截器（而且它在请求路径上）时，这个人经控制台的调用没有封进去的令牌的话，后端在主体令牌里说的
        原因；封进去了、或者网关上没有拦截器，是 ``None``。"""
        world = self.wiring
        if not (world.interceptor_attached and world.interceptor_in_path):
            return None
        if identity.get("admin") or self.idp.users.get(identity["email"]) is None:
            return self.hub_states_for_the_builtin_admin or ""  # 没说原因：拦截器读成 not_stated
        return None if self.console_carries_the_user else "token_unavailable"

    def tool_for(self, identity: dict[str, Any], name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        tool, world = name.split("___", 1)[1], self.wiring
        unsealed = self.unsealed(identity)
        if unsealed is not None:  # 一轮对话里的调用：运行时把拦截器的拒绝压平成工具结果（“试调一个工具”那条路由自己答）
            denial = product_source.interceptor_denial("no_user_token", unsealed)
            return {"content": [{"type": "text", "text": "Tool execution failed: " + denial["message"]}], "isError": True}
        user = None if identity.get("admin") else self.idp.users.get(identity["email"])
        reason = "builtin_admin" if user is None else None
        if user is not None and not self.console_carries_the_user:
            user, reason = None, "token_unavailable"
        if not world.interceptor_attached:
            # 网关上没有拦截器：后端不换任何人的令牌，只带调用方引用和原因词，专用服务按“没带令牌”拒
            user, reason = None, "interceptor_missing"
        acting = user if self.coa_reads_the_user_token else None
        allowed = acting is not None and ("Admin" in acting["groups"] or acting["email"] in self.granted_users)
        if acting is not None and not allowed and self.ungranted_user_falls_back:
            acting = None
        # 接线的假专用服务按“没带令牌就拒”做。这里借它的缺陷开关（``service_fallback``）来表示两件事：
        # 这个用户自己的授权（``granted`` = 他有没有授权），和三种还会按服务身份回答的缺陷。
        fallback = acting is None and (not self.coa_reads_the_user_token or self.coa_answers_without_a_user
                                       or (user is not None and self.ungranted_user_falls_back))
        before, saved = len(world.audit), (world.granted, world.service_fallback)
        if acting is not None:
            world.granted, world.service_fallback = allowed, True
        elif fallback:
            world.service_fallback = True
        try:
            text, is_error = world.tool_call(tool, arguments)
        finally:
            world.granted, world.service_fallback = saved
        for event in world.audit[before:]:
            line = json.loads(event["message"])
            line.update({"namespace": self.audit_namespace, "principal": self.audit_principal, "caller_agent_id": "hub", "caller_session_id": None,
                         "caller_turn": _next("turn-")})
            if line["outcome"] == "refused":
                line["outcome"] = self.audit_outcome_of_a_refusal
                if acting is not None and line["reason"] == "no_grant":
                    line["reason"] = self.user_refusal_reason
            if self.coa_reads_the_user_token:  # 旧的专用服务不写这四个字段
                named = acting is not None and self.audit_names_the_user
                line.update({
                    "identity": (self.audit_identity_of_a_user if acting is not None
                                 else self.audit_identity_of_the_service if fallback else None),
                    "end_user": None if not named or self.audit_omits_the_subject else (self.audit_subject or acting["sub"]),
                    "end_user_email": acting["email"] if named else None,
                    "no_user_reason": reason if acting is None and self.audit_gives_the_reason else None,
                })
                if acting is None and self.service_line_names_a_stale_user:
                    line.update({"end_user": "sub-of-the-previous-caller", "end_user_email": "previous-caller@example.com"})
            event["message"] = json.dumps(line)
        # 接线的假专用服务这一次是按“没带令牌”拒绝的（文本里只有代码，没有主体和命名空间）：换成对一个用户的拒绝。
        if is_error and acting is not None and "coa.identity.no_user" in text:
            code = "coa.identity.not_authorized: " if self.refusal_carries_the_code else ""
            text = f"Error executing tool {tool}: {code}the signed-in user holds no grant on this namespace that allows the tool"
        elif not is_error and acting is not None and self.user_sees is not None:
            text = self.user_sees
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    def transport(self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float) -> tuple[int, list[tuple[str, str]], str]:
        parsed = urllib.parse.urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        self.requests.append((method, f"{origin}{parsed.path}"))
        self.sent.append((f"{origin}{parsed.path}", dict(headers)))
        if origin in self.unreachable:
            raise HttpError(f"{method} {origin}{parsed.path}: ConnectionRefusedError")
        query = dict(urllib.parse.parse_qsl(parsed.query))
        kind = headers.get("Content-Type", "")
        if origin == CONSOLE:
            document = json.loads(body) if body and kind == "application/json" else None
            return self.console.handle(method, parsed.path, query, headers, document)
        if origin == ENTRY and parsed.path.startswith("/api/"):  # 绕过控制台直接找 COA 的入口
            trusted = {"cookie": "Cookie" in headers, "bearer": "Authorization" in headers, "anyone": True}.get(self.entry_trusts, False)
            return self.coa_api(parsed.path[len("/api"):], FIRST_ADMIN_EMAIL if trusted else None)
        if origin == ENTRY:
            form = dict(urllib.parse.parse_qsl(body.decode())) if body and kind.startswith("application/x-www-form-urlencoded") else {}
            return self.idp.handle(method, parsed.path, query, headers, form)
        raise HttpError(f"{method} {origin}: 不是这套假环境的地址")

    # -- 驱动的依赖 --

    def run_wiring(self, argv: list[str]) -> tuple[int, dict[str, Any]]:
        self.aws.append(("coa-wiring", argv[0]))
        return cli.run_wiring(argv, deps_factory=lambda args, ids: wiring_fakes.make_deps(self.wiring), now=self.clock.now, environ={})

    def deps(self, environ: dict[str, str] | None = None) -> items.Deps:
        return items.Deps(
            transport=self.transport, ssm=Ssm(self), lambda_=Lambda(self), secrets=Secrets(self), wiring=self.run_wiring,
            now=self.clock.now, monotonic=self.clock.monotonic, sleep=self.clock.sleep,
            environ=ADMIN_ENVIRON if environ is None else environ, aws=self.stores.client,
        )

    def ready_first_admin(self) -> None:
        """第一个管理员已经选过密码，并且在控制台里有一个已批准的账号（别的测试的前提）。"""
        user = self.idp.users[FIRST_ADMIN_EMAIL]
        self.idp.replaced[FIRST_ADMIN_EMAIL] = user["password"]
        user["password"], user["temporary"] = CHOSEN_PASSWORD, False
        self.console.users["user-first"] = {"id": "user-first", "username": "admin", "email": FIRST_ADMIN_EMAIL, "role": "member",
                                            "status": "active", "workspaces": [WORKSPACE], "idp_sub": user["sub"], "epoch": 0}

    def ready_model(self) -> None:
        """模型提供方和模型已经由人在控制台里登记好。"""
        self.console.providers["mp_ready"] = {
            "id": "mp_ready", "name": PROVIDER, "kind": "openai_compatible", "label": PROVIDER, "base_url": MODEL_URL,
            "credential_provider": f"launchpad-{PROVIDER}-v3", "credential_ssm_parameter": f"launchpad-{PROVIDER}-v3-api-key",
            "enabled": True, "scope": "workspace", "configured": True, "key_version": 1,
        }
        self.console.models["md_ready"] = {"id": "md_ready", "provider_id": "mp_ready", "provider": PROVIDER, "api_model_name": MODEL,
                                           "model_id": f"{PROVIDER}/{MODEL}", "enabled": True, "tools": True}


ADMIN_ENVIRON = {"E2E_ADMIN_USER": FIRST_ADMIN, "E2E_ADMIN_PASSWORD": CHOSEN_PASSWORD}


def base_args(ca_file: str, evidence_dir: str) -> list[str]:
    """命令行上的全部环境标识。"""
    return [
        *wiring_fakes.BASE_ARGS, "--principal", PRINCIPAL, "--namespace-id", NAMESPACE,
        "--console-url", CONSOLE, "--issuer", ISSUER, "--ca-file", ca_file, "--console-workspace", WORKSPACE,
        "--console-user", BUILTIN_ADMIN, "--console-password-parameter", PARAMETER, "--evidence-dir", evidence_dir,
    ]


def item_args(fixture: str) -> list[str]:
    """各项自己的参数。"""
    return [
        "--model-provider-name", PROVIDER, "--model-base-url", MODEL_URL, "--model-name", MODEL,
        "--fixture", fixture, "--unpinned-namespace-id", OTHER_NAMESPACE,
        "--data-user-login", wiring_fakes.USER_LOGIN, "--data-user-password-parameter", "smoke-analyst-password-v3",
        "--expect-calls-per-minute", "300", "--expect-calls-per-day", "50000",
        "--concurrent-sign-ins", "5", "--launchpad-stack-name", HOST_STACK,
        "--agent-questions", str(pathlib.Path(fixture).with_name("agent-questions.json")),
    ]


__all__ = ["ADMIN_ENVIRON", "CONSOLE", "ENTRY", "ISSUER", "Env", "RUNTIME_ARN", "base_args", "item_args", "wiring_cli"]
