"""HTTPS 客户端：只信任给定的一份 CA，自己管 Cookie，不自动跟随重定向。

``Agent`` 相当于一个浏览器会话：登录是一串重定向（控制台 → 身份源 → 控制台），每一跳往哪去、带了哪些 Cookie、
回来的是登录表单还是回跳，都是要判定的东西，所以一跳一跳地走。Cookie 按主机名和路径前缀发送（与浏览器相同，
不分端口），值不进任何输出。

传输是一个可调用对象 ``(方法, 地址, 请求头, 正文, 超时) -> (状态, 响应头的列表, 正文)``；单元测试里换成假的。
"""

from __future__ import annotations

import email.utils
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

Transport = Callable[[str, str, dict[str, str], bytes | None, float], tuple[int, list[tuple[str, str]], str]]

DEFAULT_TIMEOUT = 60.0


class HttpError(Exception):
    """连不上，或者证书不是那份 CA 签的。消息里没有凭证。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class UrllibTransport:
    """只信任 ``ca_file``；没有"不校验证书"的选项。3xx 原样返回。"""

    def __init__(self, ca_file: str) -> None:
        context = ssl.create_default_context(cafile=ca_file)
        self._opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context), _NoRedirect())

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float
    ) -> tuple[int, list[tuple[str, str]], str]:
        if not url.startswith("https://"):
            raise HttpError(f"只发 https 请求：{url.split('?')[0]}")
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return response.status, list(response.headers.items()), response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            return error.code, list(error.headers.items()), error.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as error:
            reason = getattr(error, "reason", error)
            raise HttpError(f"{method} {url.split('?')[0]}: {type(reason).__name__}: {reason}") from error


@dataclass
class Response:
    status: int
    headers: list[tuple[str, str]]
    text: str
    url: str

    def header(self, name: str) -> str | None:
        return next((value for key, value in self.headers if key.lower() == name.lower()), None)

    def all(self, name: str) -> list[str]:
        return [value for key, value in self.headers if key.lower() == name.lower()]

    @property
    def location(self) -> str | None:
        """重定向的目标，补成绝对地址。"""
        value = self.header("Location")
        return urllib.parse.urljoin(self.url, value) if value else None

    def json(self) -> Any:
        try:
            return json.loads(self.text) if self.text else None
        except ValueError:
            return None

    @property
    def code(self) -> str | None:
        """错误应答里的错误码（``{"code": …}``）。"""
        document = self.json()
        return document.get("code") if isinstance(document, dict) else None


@dataclass
class Cookie:
    name: str
    value: str
    path: str
    attributes: dict[str, str] = field(default_factory=dict)  # 小写的属性名 → 值（没有值的是空串）

    def facts(self) -> dict[str, Any]:
        """属性，不含值：给结果文件用。"""
        return {
            "path": self.path,
            "httpOnly": "httponly" in self.attributes,
            "secure": "secure" in self.attributes,
            "sameSite": self.attributes.get("samesite", "").lower() or None,
            "maxAge": int(self.attributes["max-age"]) if self.attributes.get("max-age", "").lstrip("-").isdigit() else None,
            "looksLikeAToken": self.value.startswith("eyJ"),
        }


def _parse_set_cookie(header: str, request_path: str) -> tuple[Cookie, bool] | None:
    """一条 ``Set-Cookie``。返回（Cookie，是不是删除）；读不懂的返回 ``None``。"""
    parts = [part.strip() for part in header.split(";")]
    if not parts or "=" not in parts[0]:
        return None
    name, value = parts[0].split("=", 1)
    attributes: dict[str, str] = {}
    for part in parts[1:]:
        key, _, attribute = part.partition("=")
        attributes[key.strip().lower()] = attribute.strip()
    path = attributes.get("path") or ""
    if not path.startswith("/"):  # 没给路径：请求路径的目录（RFC 6265 §5.1.4）
        path = request_path[: request_path.rfind("/")] or "/"
    expired = False
    max_age = attributes.get("max-age")
    if max_age is not None and max_age.lstrip("-").isdigit():
        expired = int(max_age) <= 0
    elif attributes.get("expires"):
        try:
            expired = email.utils.parsedate_to_datetime(attributes["expires"]).timestamp() <= time.time()
        except (TypeError, ValueError):
            expired = False
    return Cookie(name.strip(), value.strip().strip('"'), path, attributes), expired


def _path_matches(cookie_path: str, request_path: str) -> bool:
    if request_path == cookie_path:
        return True
    if not request_path.startswith(cookie_path):
        return False
    return cookie_path.endswith("/") or request_path[len(cookie_path)] == "/"


class Agent:
    """一个浏览器会话：一只 Cookie 罐，一个传输。"""

    def __init__(self, transport: Transport, *, user_agent: str = "lpcoa-acceptance") -> None:
        self._transport = transport
        self._user_agent = user_agent
        self._jar: dict[str, dict[tuple[str, str], Cookie]] = {}  # 主机名 → (名字, 路径) → Cookie

    # ---- Cookie ----

    def cookies(self, url: str) -> list[Cookie]:
        """这个地址会带上的 Cookie。"""
        parsed = urllib.parse.urlsplit(url)
        path = parsed.path or "/"
        found = [c for c in self._jar.get(parsed.hostname or "", {}).values() if _path_matches(c.path, path)]
        return sorted(found, key=lambda c: -len(c.path))

    def cookie(self, host_url: str, name: str) -> Cookie | None:
        """这个主机上名为 ``name`` 的 Cookie（不论路径）。"""
        host = urllib.parse.urlsplit(host_url).hostname or ""
        return next((c for c in self._jar.get(host, {}).values() if c.name == name), None)


    def put_cookie(self, host_url: str, cookie: Cookie) -> None:
        """放一个 Cookie 进去（把登出之前的会话 Cookie 再放回来，看它还认不认）。"""
        host = urllib.parse.urlsplit(host_url).hostname or ""
        self._jar.setdefault(host, {})[(cookie.name, cookie.path)] = cookie

    def _store(self, url: str, headers: list[tuple[str, str]]) -> None:
        parsed = urllib.parse.urlsplit(url)
        jar = self._jar.setdefault(parsed.hostname or "", {})
        for key, value in headers:
            if key.lower() != "set-cookie":
                continue
            read = _parse_set_cookie(value, parsed.path or "/")
            if read is None:
                continue
            cookie, expired = read
            if expired or cookie.value == "":
                jar.pop((cookie.name, cookie.path), None)
            else:
                jar[(cookie.name, cookie.path)] = cookie

    # ---- 请求 ----

    def request(
        self,
        method: str,
        url: str,
        *,
        json_body: Any = None,
        form: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        cookies: bool = True,
    ) -> Response:
        sent = {"Accept": "application/json, text/html;q=0.9, */*;q=0.8", "User-Agent": self._user_agent}
        body: bytes | None = None
        if json_body is not None:
            body = json.dumps(json_body).encode("utf-8")
            sent["Content-Type"] = "application/json"
        elif form is not None:
            body = urllib.parse.urlencode(form).encode("utf-8")
            sent["Content-Type"] = "application/x-www-form-urlencoded"
        if cookies:
            jar = self.cookies(url)
            if jar:
                sent["Cookie"] = "; ".join(f"{c.name}={c.value}" for c in jar)
        sent.update(headers or {})
        status, response_headers, text = self._transport(method, url, sent, body, timeout)
        if cookies:
            self._store(url, response_headers)
        return Response(status, response_headers, text, url)

    def get(self, url: str, **kwargs: Any) -> Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> Response:
        return self.request("POST", url, **kwargs)


def origin_of(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def without_query(url: str) -> str:
    """地址去掉查询串（授权码、state 不进输出）。"""
    return url.split("?", 1)[0].split("#", 1)[0]
