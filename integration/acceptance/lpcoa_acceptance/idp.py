"""身份源（Keycloak）的登录页，经 HTTP 走。

与 COA 验收脚本里的登录是同一条流程、同一张表单（``coa/e2e-cn/lib/auth.py``、``oidc.py``）：
授权码加 PKCE；表单的字段是 ``username``、``password``；操作者发的临时密码第一次登录时被要求换掉，
字段是 ``password-new``、``password-confirm``。那边用浏览器填表单，这里直接提交表单：这样离线测试不需要浏览器，
构建主机上也能跑。页面的渲染、证书告警这些只有浏览器看得到的，归 ``launchpad/tests/e2e`` 的用例和人工走查。

密码、授权码、令牌不进任何返回值的文字里；异常的消息只有页面上显示的错误文字和去掉查询串的地址。
"""

from __future__ import annotations

import base64
import hashlib
import html.parser
import json
import re
import secrets
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from .http import Agent, Response, origin_of, without_query

MAX_HOPS = 15
_ERROR_IDS = ("input-error",)
_ERROR_CLASSES = ("kc-feedback-text", "alert-error", "pf-m-error", "pf-m-danger")
_VOID = frozenset({"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"})


class IdpError(Exception):
    """身份源没有按预期作答（不是"拒绝登录"：那是一种结果，见 ``Refused``）。"""


class Refused(IdpError):  # noqa: N818 - 拒绝是一种结果
    """身份源拒绝了这次登录。``said`` 是页面上的错误文字。"""

    def __init__(self, said: str) -> None:
        super().__init__(f"身份源拒绝登录：{said or '页面上没有错误文字'}")
        self.said = said


class FormShown(IdpError):  # noqa: N818
    """本该不出现表单的地方出现了登录表单（会话不在了）。"""


class NewPasswordRequired(IdpError):  # noqa: N818
    """身份源要求换密码，而调用方没有给新密码。"""


@dataclass
class Account:
    """身份源里的一个账号。``password`` 在被要求换密码之后就地换成新的，同一个对象之后还能登录。"""

    login: str
    password: str
    new_password: str | None = None  # 被要求换密码时用它


@dataclass
class Walk:
    """从授权地址走到回跳地址的经过。"""

    location: str  # 回跳地址（带授权码；不进输出）
    form_shown: bool = False
    password_changed: bool = False
    hops: list[str] = field(default_factory=list)  # 去掉查询串的地址


@dataclass
class Form:
    action: str
    method: str
    fields: dict[str, tuple[str, str]]  # 名字 → (type, value)


class _Page(html.parser.HTMLParser):
    """页面上的表单，以及错误提示的文字。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[Form] = []
        self.errors: list[str] = []
        self.title = ""
        self._form: Form | None = None
        self._stack: list[bool] = []  # 每个打开的元素：它是不是错误提示（或在错误提示里）
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        if tag == "form":
            self._form = Form(attributes.get("action", ""), attributes.get("method", "get").lower(), {})
            self.forms.append(self._form)
        elif tag in ("input", "button") and self._form is not None and attributes.get("name"):
            kind = attributes.get("type", "text" if tag == "input" else "submit").lower()
            if tag == "input":
                self._form.fields[attributes["name"]] = (kind, attributes.get("value", ""))
        if tag == "title":
            self._in_title = True
        if tag in _VOID:
            return
        classes = attributes.get("class", "").split()
        is_error = attributes.get("id", "").startswith(_ERROR_IDS) or any(c in _ERROR_CLASSES for c in classes)
        self._stack.append(is_error or (bool(self._stack) and self._stack[-1]))

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self._form = None
        if tag == "title":
            self._in_title = False
        if tag not in _VOID and self._stack:
            self._stack.pop()

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if not text:
            return
        if self._in_title:
            self.title = text
        elif self._stack and self._stack[-1]:
            self.errors.append(text)

    @property
    def said(self) -> str:
        return " | ".join(dict.fromkeys(self.errors))[:300]


def read_page(text: str) -> _Page:
    page = _Page()
    page.feed(text)
    return page


def _submit(agent: Agent, response: Response, form: Form, values: dict[str, str]) -> Response:
    """提交表单：隐藏字段照原样带上，``values`` 里的填进去。"""
    data = {name: value for name, (kind, value) in form.fields.items() if kind == "hidden"}
    data.update(values)
    action = urllib.parse.urljoin(response.url, form.action)
    if origin_of(action) != origin_of(response.url):
        raise IdpError(f"登录表单要提交到别的地址 {origin_of(action)}，不提交")
    return agent.post(action, form=data, headers={"Origin": origin_of(response.url), "Referer": without_query(response.url)})


def walk(agent: Agent, url: str, account: Account | None, callback: str, *, issuer: str) -> Walk:
    """从授权地址 ``url`` 一跳一跳走到以 ``callback`` 开头的回跳地址。

    中途只允许停在 ``issuer`` 之下的页面上：出现登录表单就用 ``account`` 登录（``account`` 为 ``None`` 时抛
    ``FormShown``），被要求换密码就换成 ``account.new_password``。提交之后又回到登录表单，就是被拒绝了。
    """
    result = Walk(location="")
    submitted = False
    response = agent.get(url)
    for _ in range(MAX_HOPS):
        result.hops.append(f"{response.status} {without_query(response.url)}")
        if response.status in (301, 302, 303, 307, 308):
            target = response.location
            if not target:
                raise IdpError(f"{without_query(response.url)} 重定向了但没有 Location")
            if target.startswith(callback):
                result.location = target
                return result
            if not target.startswith(issuer.rstrip("/") + "/"):
                raise IdpError(f"登录被带到了身份源之外的地址 {without_query(target)}")
            response = agent.get(target)
            continue
        page = read_page(response.text)
        change = next((f for f in page.forms if "password-new" in f.fields), None)
        login = next((f for f in page.forms if "password" in f.fields), None)
        if change is not None:
            if account is None or not account.new_password:
                raise NewPasswordRequired("身份源要求先换密码（临时密码），而这一步没有准备新密码")
            response = _submit(
                agent, response, change, {"password-new": account.new_password, "password-confirm": account.new_password}
            )
            account.password, account.new_password = account.new_password, None
            result.password_changed = True
            continue
        if login is not None:
            if submitted:
                raise Refused(page.said)
            if account is None:
                raise FormShown(f"{without_query(response.url)} 出现了登录表单")
            values = {"password": account.password}
            if login.fields.get("username", ("", ""))[0] not in ("hidden", ""):
                values["username"] = account.login
            response = _submit(agent, response, login, values)
            result.form_shown = True
            submitted = True
            continue
        if submitted or page.said:
            raise Refused(page.said or page.title)
        raise IdpError(
            f"{without_query(response.url)} 应答 {response.status}，既不是重定向也没有认识的表单"
            f"（标题：{page.title[:80]!r}；表单字段：{[sorted(f.fields) for f in page.forms]}）"
        )
    raise IdpError(f"走了 {MAX_HOPS} 跳还没有回到应用：{result.hops[-3:]}")


# ---- 申请账户（身份源自己的申请页） --------------------------------------------------------

#: 一个人不经控制台、自己装的 MCP 客户端：realm 里除控制台之外唯一让人登录的客户端，和它登记的回跳地址
#: （coa/idp/init/idp_init.py 的 DEFAULT_CLIENT_ID、MCP_LOOPBACK_REDIRECT）。
MCP_CLIENT = "coa-mcp-cli"
MCP_REDIRECT = "http://localhost:9876/oauth/callback"
#: 账号自助页（改自己的密码）的客户端：realm 里第三个让人登录的地方
ACCOUNT_CLIENT = "account-console"
#: 向令牌端点直接递密码时挨个试的客户端：控制台的、MCP 的，和 Keycloak 在每个 realm 里自带的六个
#: （coa/idp/init/idp_init.py 的 BUILT_IN_CLIENTS）。哪一个都不该答应。
TOKEN_CLIENTS = ("launchpad-web", MCP_CLIENT, "account", ACCOUNT_CLIENT, "admin-cli", "broker", "realm-management", "security-admin-console")


def code_clients(issuer: str) -> list[tuple[str, str]]:
    """控制台之外让人登录的两个客户端和各自登记的回跳地址。"""
    return [(MCP_CLIENT, MCP_REDIRECT), (ACCOUNT_CLIENT, f"{issuer}/account/")]
#: 申请表上必有的三个字段；联系邮箱那一栏叫 contactEmail（coa/idp/init/registration.py 的 CONTACT_ATTRIBUTE）。
APPLICATION_FIELDS = ("username", "password", "password-confirm")
CONTACT_FIELD = "contactEmail"
_REGISTRATION_LINK = re.compile(r'href="([^"]*login-actions/registration[^"]*)"')


def offers_applications(document: dict[str, Any]) -> bool:
    """身份源在发现文档里自己说的：收不收"建账号"的请求（``prompt=create``）。申请页开着才有这一项，
    控制台也是按它决定登录页上出不出"申请账户"（launchpad 的 ``idp_applications.offered``）。"""
    values = document.get("prompt_values_supported")
    return isinstance(values, list) and "create" in values


def application_link(page_text: str) -> str | None:
    """登录页上通往申请页的链接（没有就是 ``None``）。"""
    found = _REGISTRATION_LINK.search(page_text)
    return html.unescape(found.group(1)) if found else None


def application_form(page_text: str) -> Form | None:
    """页面上的申请表：能填登录名、密码两遍的那张表单。"""
    return next((form for form in read_page(page_text).forms if set(APPLICATION_FIELDS) <= set(form.fields)), None)


def _said(response: Response) -> str:
    """一页说的话：错误提示；身份源按 JSON 答的时候是它的 ``error``；都没有就是标题。"""
    page = read_page(response.text)
    if page.said:
        return page.said
    try:
        document = json.loads(response.text)
    except ValueError:
        document = None
    if isinstance(document, dict):
        return str(document.get("error_description") or document.get("error") or "")[:300]
    return page.title[:300]


@dataclass
class Applied:
    """一次申请走到了哪。"""

    form_fields: list[str] = field(default_factory=list)  # 申请表上的字段名；没有出现申请表时为空
    submitted: bool = False
    status: int = 0  # 最后停在的那一页的状态码
    said: str = ""  # 那一页说的话（截短）
    form_again: bool = False  # 提交之后又是申请表：没有被接受
    reached_the_application: bool = False  # 被带回了应用的回跳地址：申请人等于登录了

    def brief(self) -> dict[str, Any]:
        return {"form_fields": self.form_fields, "submitted": self.submitted, "status": self.status, "said": self.said,
                "form_again": self.form_again, "reached_the_application": self.reached_the_application}


def apply(agent: Agent, url: str, *, login: str, password: str, contact: str, callback: str, issuer: str) -> Applied:
    """打开申请页 ``url``（带 ``prompt=create`` 的授权地址，或登录页上的申请链接），填表提交，走到停下为止。

    只在 ``issuer`` 之下走。被带到以 ``callback`` 开头的地址就停（``reached_the_application``）：那是身份源发了授权码。
    """
    result = Applied()

    def settle(response: Response) -> Response | None:
        for _ in range(MAX_HOPS):
            if response.status not in (301, 302, 303, 307, 308):
                return response
            target = response.location
            if not target:
                raise IdpError(f"{without_query(response.url)} 重定向了但没有 Location")
            if target.startswith(callback):
                result.reached_the_application = True
                return None
            if not target.startswith(issuer.rstrip("/") + "/"):
                raise IdpError(f"申请被带到了身份源之外的地址 {without_query(target)}")
            response = agent.get(target)
        raise IdpError(f"走了 {MAX_HOPS} 跳还没有停下")

    shown = settle(agent.get(url))
    if shown is None:
        return result
    form = application_form(shown.text)
    if form is None:
        result.status, result.said = shown.status, _said(shown)
        return result
    result.form_fields = sorted(form.fields)
    values = {"username": login, "password": password, "password-confirm": password}
    if CONTACT_FIELD in form.fields:
        values[CONTACT_FIELD] = contact
    answer = settle(_submit(agent, shown, form, values))
    result.submitted = True
    if answer is not None:
        result.status, result.said = answer.status, _said(answer)
        result.form_again = application_form(answer.text) is not None
    return result


def password_grant(agent: Agent, token_endpoint: str, client_id: str, login: str, password: str) -> Response:
    """拿登录名和密码直接向令牌端点要令牌（不经页面）。realm 的客户端都不该答应。"""
    form = {"grant_type": "password", "client_id": client_id, "username": login, "password": password, "scope": "openid"}
    return agent.post(token_endpoint, form=form, cookies=False)


# ---- 发现文档、PKCE、令牌 ------------------------------------------------------------------


def sign_out_at_the_provider(agent: Agent, end_session_endpoint: str) -> bool:
    """这个浏览器会话的人在身份源那一侧登出：打开身份源自己的登出地址，页面上点"确认"。

    浏览器手里没有 ID 令牌（它留在控制台后端），所以身份源先问一句再登出；返回有没有走完。
    """
    response = agent.get(end_session_endpoint)
    form = next((f for f in read_page(response.text).forms if "confirmLogout" in f.fields), None)
    if response.status != 200 or form is None:
        return False
    done = _submit(agent, response, form, {"confirmLogout": form.fields["confirmLogout"][1]})
    return done.status in (200, 302) and not any("confirmLogout" in f.fields for f in read_page(done.text).forms)


def discovery(agent: Agent, issuer: str) -> dict[str, Any]:
    response = agent.get(issuer.rstrip("/") + "/.well-known/openid-configuration", cookies=False)
    document = response.json()
    if response.status != 200 or not isinstance(document, dict):
        raise IdpError(f"读不到发现文档：HTTP {response.status}")
    return document


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def authorization_url(endpoint: str, client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    query = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "scope": "openid email profile",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return endpoint + "?" + urllib.parse.urlencode(query)


def exchange(
    agent: Agent, token_endpoint: str, client_id: str, code: str, redirect_uri: str, verifier: str, *, origin: str
) -> Response:
    """公开客户端拿授权码换令牌，像浏览器里的页面那样带着 ``Origin``。"""
    form = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": verifier,
    }
    return agent.post(token_endpoint, form=form, headers={"Origin": origin}, cookies=False)


def claims(token: str) -> dict[str, Any]:
    """JWT 的载荷，不验签（只为证据：签发者、受众、有效期）。"""
    try:
        part = token.split(".")[1]
        document = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}
    return document if isinstance(document, dict) else {}


def safe_claims(token: str) -> dict[str, Any]:
    kept = ("iss", "aud", "azp", "exp", "iat", "groups", "email_verified")
    document = claims(token)
    return {key: document[key] for key in kept if key in document}
