"""Screening of the identity provider's registration form: who may submit it how often, and under which name.

The provider that is deployed with the product lets a person apply for an account on its own page
(docs/cn/interfaces/idp.md, section 8a). The entry is public and that page creates an account with every
submission, so the entry looks at each submission before it forwards it:

* **how often** - a bound per source address and a bound for all sources together, over one window. A submission
  beyond either is answered 429 and never reaches the provider. There is no challenge to solve and no mail to
  confirm in this deployment; the bounds are what keeps the number of accounts a stranger can create small, and
  the provider closes the form by itself once too many applications wait.
* **under which name** - the login name must have the form every account's has and must not be a reserved one.
  The provider's own form would take ``Admin`` (it lowers the case) or somebody's e-mail address as a login name,
  and answers "taken" for an address that belongs to an account: refusing those names here keeps the form from
  saying which addresses have an account.

A submission is forwarded byte for byte: the entry reads the form to decide, it never rewrites it. To leave no
room for the two sides to read the same bytes differently, a submission whose body is not one plain
``application/x-www-form-urlencoded`` UTF-8 form with exactly one login name is refused, not guessed at.

The rule for a login name and the reserved names are those of the provider's initializer
(``idp/init/registration.py``, held here in ``bundled_idp.py``); ``tests/test_idp_contract.py`` keeps the two
equal. The initializer applies them again when an application is approved, so a name that got past this screen
still cannot be approved.
"""

from __future__ import annotations

import base64
import hashlib
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qsl

from aiohttp import web

from .bundled_idp import (
    LOGIN_NAME,
    REGISTRATION_LOCALE_FIELD,
    REGISTRATION_NAME_FIELD,
    RESERVED_LOGIN_FRAGMENTS,
    RESERVED_LOGIN_NAMES,
    RESERVED_LOGIN_PREFIXES,
)

FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
# A registration form has a handful of fields; more than this is not one.
_MAX_FIELDS = 32

# What the applicant reads. Short, in the two languages of the console; the page the form came from says which.
_TEXTS = {
    "zh-CN": {
        "title": "申请账户",
        "back": "请返回上一页，修改后重新提交。",
        "back_button": "返回上一页",
        "too_often": "申请过于频繁，请稍后再试。",
        "too_often_wait": "申请过于频繁。请在约 {minutes} 分钟后再试。",
        "malformed": "这个申请表单无法处理，请重新打开申请页面。",
        "name_form": "登录名须为 3 到 32 位：小写字母或数字开头，之后可用小写字母、数字、点、下划线、连字符。",
        # The provider's own sentence for a name that is taken: a reserved name is not told apart from one.
        "name_reserved": "这个登录名不能用，请换一个。",
    },
    "en": {
        "title": "Apply for an account",
        "back": "Go back to the previous page, change it and submit again.",
        "back_button": "Back",
        "too_often": "Too many applications. Try again later.",
        "too_often_wait": "Too many applications. Try again in about {minutes} minutes.",
        "malformed": "This form cannot be processed. Open the application page again.",
        "name_form": "A login name is 3 to 32 characters: a lower-case letter or a digit, then lower-case letters, "
        "digits, '.', '_' or '-'.",
        "name_reserved": "This login name is not available. Choose another.",
    },
}
_DEFAULT_LOCALE = "zh-CN"


def login_name_problem(name: str) -> str | None:
    """``"name_form"`` or ``"name_reserved"`` when *name* cannot be applied for, else ``None``."""
    if not LOGIN_NAME.fullmatch(name):
        return "name_form"
    if (
        name in RESERVED_LOGIN_NAMES
        or name.startswith(RESERVED_LOGIN_PREFIXES)
        or any(fragment in name for fragment in RESERVED_LOGIN_FRAGMENTS)
    ):
        return "name_reserved"
    return None


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a submission is not forwarded: the status to answer with and the text to show."""

    status: int
    reason: str
    retry_after: int = 0


class SubmissionWindow:
    """How many submissions arrived lately: per source address, and - of those forwarded - in all.

    Two counts, taken at two moments, so that what one source sends cannot use up what is
    there for everybody:

    * :meth:`admit` - before a byte of the body is read: every submission of a source counts
      against **that source**, also one that is then refused for its content (trying names
      is bounded like applying);
    * :meth:`admit_forward` - once the content was found in order: only a submission that is
      about to reach the provider counts against the **total**. A source can therefore take
      at most its own share (``per_address``) of the total, however much it sends.

    A refused submission is not remembered and pushes nobody's window further out. What is
    remembered is bounded: the forwarded ones by the total, the per-source ones by
    ``max_tracked`` - beyond that many in one window nothing more is admitted from anybody
    (thousands of sources at once; the provider's own cap on waiting applications would be
    reached long before).

    Where the entry sees one source address for everybody (a load balancer that does not
    keep the client's address), there is one bucket: ``per_address`` is then the bound for
    all applicants together and the total is never reached.
    """

    def __init__(
        self,
        *,
        per_address: int,
        total: int,
        window_seconds: float,
        clock: Callable[[], float] = time.monotonic,
        max_tracked: int = 10_000,
    ) -> None:
        """Create an empty window."""
        self.per_address = per_address
        self.total = total
        self.window_seconds = window_seconds
        self.max_tracked = max_tracked
        self._clock = clock
        self._tried: deque[tuple[float, str]] = deque()
        self._forwarded: deque[float] = deque()

    def _wait(self, since: float, now: float) -> int:
        return max(1, int(since + self.window_seconds - now) + 1)

    def admit(self, address: str) -> int:
        """Count one submission from *address*. Returns 0 when it may be read, else the seconds to wait."""
        now = self._clock()
        while self._tried and now - self._tried[0][0] >= self.window_seconds:
            self._tried.popleft()
        own = [stamp for stamp, source in self._tried if source == address]
        if len(own) >= self.per_address:
            # Room for this address again once its oldest submission in the window has left it.
            return self._wait(own[len(own) - self.per_address], now)
        if len(self._tried) >= self.max_tracked:
            return self._wait(self._tried[0][0], now)
        self._tried.append((now, address))
        return 0

    def admit_forward(self) -> int:
        """Count one submission that is about to be forwarded. Returns 0 when it may be, else the seconds to wait."""
        now = self._clock()
        while self._forwarded and now - self._forwarded[0] >= self.window_seconds:
            self._forwarded.popleft()
        if len(self._forwarded) >= self.total:
            return self._wait(self._forwarded[len(self._forwarded) - self.total], now)
        self._forwarded.append(now)
        return 0


def _is_plain_form(content_type: str) -> bool:
    """Whether the header names a URL-encoded form in UTF-8 (stated or by default), and nothing else."""
    media, _, parameters = content_type.partition(";")
    if media.strip().lower() != FORM_CONTENT_TYPE:
        return False
    for parameter in parameters.split(";"):
        name, _, value = parameter.strip().partition("=")
        if not name:
            continue
        if name.lower() != "charset" or value.strip().strip('"').lower() not in ("utf-8", "utf8"):
            return False
    return True


def screen(content_type: str, body: bytes) -> tuple[Refusal | None, str]:
    """Decide on a submission's body. Returns ``(refusal or None, the language to answer in)``."""
    locale = _DEFAULT_LOCALE
    if not _is_plain_form(content_type):
        return Refusal(415, "malformed"), locale
    if b";" in body:
        # A browser never sends a raw ";" in such a form (it is escaped), and some servers read it as a second
        # separator: a body that would then hold another login name than the one read here is not forwarded.
        return Refusal(400, "malformed"), locale
    try:
        fields = parse_qsl(
            body.decode("utf-8", errors="strict"),
            keep_blank_values=True,
            strict_parsing=bool(body),
            encoding="utf-8",
            errors="strict",
            max_num_fields=_MAX_FIELDS,
        )
    except (UnicodeDecodeError, ValueError):
        return Refusal(400, "malformed"), locale
    languages = [value for key, value in fields if key == REGISTRATION_LOCALE_FIELD]
    if languages and languages[-1] in _TEXTS:
        locale = languages[-1]
    # A field name is compared as the provider compares it: exactly. A name it would not read is not ours either;
    # a second login name is refused, because which of two a server takes is its own business.
    names = [value for key, value in fields if key == REGISTRATION_NAME_FIELD]
    if len(names) != 1:
        return Refusal(400, "malformed"), locale
    problem = login_name_problem(names[0])
    return (Refusal(400, problem) if problem else None), locale


# The page stands where the provider's own notice pages stand (the applicant came from its form), so it wears
# the same look: the values of the console's design variables (launchpad/frontend/src/theme/tokens.css; the
# provider's login theme holds them as --lp-*). No file is loaded: the type falls to the system's fonts.
# It has one control, a button that goes back to the form (otherwise a person who is
# refused has to find the browser's own back button).
_PAGE_STYLE = (
    "body{margin:0;background:#f9f9f9;color:#201e1b;"
    'font:400 14px/20px "Open Sans","PingFang SC","Microsoft YaHei","Noto Sans CJK SC","Helvetica Neue",Arial,'
    "sans-serif}"
    "main{box-sizing:border-box;width:400px;max-width:calc(100vw - 32px);margin:72px auto 32px;padding:20px;"
    "background:#fff;border:1px solid #e3e1de;border-radius:2px}"
    "h1{margin:0 0 16px;font-size:20px;line-height:24px;font-weight:700;color:#161512}"
    "p{margin:0 0 8px}"
    "button{margin:8px 0 0;padding:4px 16px;font:inherit;line-height:22px;color:#201e1b;background:#fff;"
    "border:1px solid #939089;border-radius:4px;cursor:pointer}"
    "button:hover{border-color:#201e1b}button:focus-visible{outline:2px solid #201e1b;outline-offset:2px}"
)
# The way back to the form the applicant came from, with what they typed still in it: the browser's own "back".
# A constant - it reads nothing of the page, the address or the request - and the only thing that runs here.
_BACK_SCRIPT = 'document.getElementById("back").addEventListener("click",function(){history.back()})'


def _admitted(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode()).digest()).decode() + "'"


# Nothing is loaded, and nothing runs but that one constant: the style block and the script are each admitted
# by their hash, so nothing a response could ever come to carry would be styled or run.
_PAGE_CSP = (
    f"default-src 'none'; style-src {_admitted(_PAGE_STYLE)}; script-src {_admitted(_BACK_SCRIPT)}; "
    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
)


def refusal_page(refusal: Refusal, locale: str = _DEFAULT_LOCALE) -> web.Response:
    """A small page of the entry's own text; it echoes nothing the client sent."""
    texts = _TEXTS.get(locale, _TEXTS[_DEFAULT_LOCALE])
    title, message, back = texts["title"], texts[refusal.reason], texts["back"]
    if refusal.reason == "too_often" and refusal.retry_after > 0:
        # How long, as the header says it, in whole minutes rounded up: what a person plans by.
        message = texts["too_often_wait"].format(minutes=-(-refusal.retry_after // 60))
    lines = [message] if refusal.reason in ("too_often", "malformed") else [message, back]
    paragraphs = "".join(f"<p>{line}</p>" for line in lines)
    page = (
        f'<!doctype html><html lang="{locale}"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>'
        f"<style>{_PAGE_STYLE}</style></head>"
        f"<body><main><h1>{title}</h1>{paragraphs}"
        f'<button type="button" id="back">{texts["back_button"]}</button></main>'
        f"<script>{_BACK_SCRIPT}</script></body></html>"
    )
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": _PAGE_CSP,
    }
    if refusal.retry_after:
        headers["Retry-After"] = str(refusal.retry_after)
    return web.Response(status=refusal.status, text=page, content_type="text/html", charset="utf-8", headers=headers)
