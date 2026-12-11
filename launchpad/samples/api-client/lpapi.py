#!/usr/bin/env python3
"""lpapi — call Launchpad agents from a terminal or a script, as yourself.

    lpapi.py --server https://<console address> --ca-file ca.pem agents
    lpapi.py --server https://<console address> --ca-file ca.pem invoke <agent id> "question"

The first call has no credential, so the tool pairs: it asks the console for one, opens the
console's confirmation page in your browser (or, without a browser, prints the address and
a code to type), and waits. You look at what the page shows, confirm, and enter your
password again at unified sign-in. The tool is then handed an access credential of YOUR
account, keeps it in a file only you can read, and calls the API with it. When the
credential stops working — seven days at most, three days without a call, or the moment
you sign out of the console — the next call pairs again.

Standard library only (Python 3.9+). Contract: launchpad/docs/cn/interfaces/api-access.md.

What it never does: send the credential anywhere but the server it was issued by, over
anything but verified TLS; follow a redirect; print the credential; accept a certificate it
was not told to trust (`--ca-file` names the console's certificate authority; there is no
"skip verification" switch).
"""
# ruff: noqa: E501 — the two message catalogues read best one message per line

from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

VERSION = "1.0"
CLIENT_NAME = f"lpapi {VERSION}"
ENV_SERVER = "LPAPI_SERVER"
ENV_CA_FILE = "LPAPI_CA_FILE"
ENV_STORE = "LPAPI_CREDENTIALS"
ENV_LANG = "LPAPI_LANG"
TIMEOUT_S = 30
INVOKE_TIMEOUT_S = 900
# the codes that mean "this credential is over": pair again, once
PAIR_AGAIN = {"auth.invalid_token", "auth.sign_in_again"}

MESSAGES = {
    "zh": {
        "pair_intro": "这个程序需要以你本人的身份调用 Agent。请在浏览器里确认（{minutes} 分钟内有效）：",
        "pair_url": "  地址：{url}",
        "pair_code": "  码：  {code}",
        "pair_opened": "已尝试在浏览器里打开确认页。页面上的码应当与上面的一致；确认后还要再输入一次密码。",
        "pair_manual": "这台机器上没有可用的浏览器：请在任意一台设备的浏览器里打开上面的地址，输入这个码。",
        "pair_waiting": "正在等待确认 …",
        "pair_done": "已配对：账户 {user}，环境 {workspace}，凭证到期 {expires}（连续 {idle} 天不用也会失效）。",
        "pair_denied": "这次请求在控制台里被拒绝了。",
        "pair_expired": "没有在有效期内确认，请重新运行。",
        "pair_wrong_user": "确认这次请求的是账户 {got}，不是预期的 {want}：凭证已交还，没有保存。",
        "stored_at": "凭证保存在 {path}（只有你能读）。",
        "store_failed": "凭证存不到 {path}（{reason}）：已交还，没有保存。换一个位置（--credentials）再试。",
        "logged_out": "已交还并删除本机保存的凭证。",
        "no_credential": "本机没有保存这个服务器的凭证。",
        "rate_limited": "调用太频繁，请在 {seconds} 秒后重试。",
        "error": "出错了：{code} {message}",
        "not_https": "服务器地址必须是 https:// 开头。",
        "need_server": "请用 --server 给出控制台地址（或设置环境变量 LPAPI_SERVER）。",
        "tls": "无法验证服务器的证书：{reason}\n如果控制台用的是自签的 CA，请用 --ca-file 给出 CA 证书文件。",
        "unreachable": "连不上 {server}：{reason}",
        "whoami": "账户 {user}（{role}），环境 {workspace}，凭证到期 {expires}，不使用的话 {idle} 失效。",
        "redirect": "服务器把请求重定向到了别处（{status}）。凭证没有跟着发过去。",
    },
    "en": {
        "pair_intro": "This program needs to call agents as you. Confirm in a browser (valid for {minutes} minutes):",
        "pair_url": "  Address: {url}",
        "pair_code": "  Code:    {code}",
        "pair_opened": "Tried to open the confirmation page in your browser. The code there must match the one above; you will be asked for your password again.",
        "pair_manual": "No browser is available on this machine: open the address above in a browser on any device and enter the code.",
        "pair_waiting": "Waiting for the confirmation ...",
        "pair_done": "Paired: account {user}, workspace {workspace}, credential ends {expires} (or after {idle} days without a call).",
        "pair_denied": "The request was declined in the console.",
        "pair_expired": "Not confirmed in time. Run again.",
        "pair_wrong_user": "The request was confirmed by account {got}, not the expected {want}: the credential was given back and not kept.",
        "stored_at": "The credential is kept in {path} (readable by you only).",
        "store_failed": "The credential could not be stored in {path} ({reason}): it was given back and not kept. Name another place (--credentials) and try again.",
        "logged_out": "The credential was given back and removed from this machine.",
        "no_credential": "No credential for this server is kept on this machine.",
        "rate_limited": "Too many calls. Try again in {seconds} seconds.",
        "error": "Error: {code} {message}",
        "not_https": "The server address must start with https://.",
        "need_server": "Name the console with --server (or set LPAPI_SERVER).",
        "tls": "The server's certificate cannot be verified: {reason}\nIf the console uses its own certificate authority, pass its certificate with --ca-file.",
        "unreachable": "Cannot reach {server}: {reason}",
        "whoami": "Account {user} ({role}), workspace {workspace}, credential ends {expires}; unused, it ends {idle}.",
        "redirect": "The server redirected the request elsewhere ({status}). The credential was not sent along.",
    },
}


def language() -> str:
    chosen = (os.environ.get(ENV_LANG) or os.environ.get("LC_ALL") or os.environ.get("LANG") or "zh").lower()
    return "en" if chosen.startswith("en") or chosen in ("c", "posix") else "zh"


def say(key: str, **values: Any) -> str:
    return MESSAGES[language()][key].format(**values)


class Failure(Exception):
    """Something the person has to know about; the message is ready to print."""


class ApiError(Failure):
    def __init__(self, status: int, code: str, message: str, detail: Any = None,
                 retry_after: int | None = None) -> None:
        super().__init__(say("error", code=code, message=message))
        self.status, self.code, self.detail, self.retry_after = status, code, detail, retry_after


# ── transport ────────────────────────────────────────────────────────────────

Response = tuple[int, dict[str, str], bytes]
Transport = Callable[[str, str, dict[str, str], bytes | None, float], Response]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is never followed: the next request would carry the credential to
    wherever the answer pointed."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def https_transport(ca_file: str | None) -> Transport:
    """Verified TLS only: the system's authorities, or the one certificate authority named
    by `ca_file`. There is deliberately no way to switch verification off."""
    context = ssl.create_default_context(cafile=ca_file or None)
    opener = urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context), _NoRedirect())

    def send(method: str, url: str, headers: dict[str, str], body: bytes | None,
             timeout: float) -> Response:
        request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
        try:
            with opener.open(request, timeout=timeout) as answer:
                return answer.status, dict(answer.headers.items()), answer.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers.items()), error.read()
        except urllib.error.URLError as error:
            reason = error.reason
            if isinstance(reason, ssl.SSLError):
                raise Failure(say("tls", reason=reason)) from None
            raise Failure(say("unreachable", server=urllib.parse.urlsplit(url).netloc,
                              reason=reason)) from None
        except (TimeoutError, OSError) as error:
            raise Failure(say("unreachable", server=urllib.parse.urlsplit(url).netloc,
                              reason=error)) from None

    def lines(method: str, url: str, headers: dict[str, str], body: bytes | None,
              timeout: float) -> tuple[int, dict[str, str], Iterator[bytes]]:
        """The same request, with the answer read line by line as it arrives (a stream)."""
        request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
        try:
            answer = opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers.items()), iter([error.read()])
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise Failure(say("unreachable", server=urllib.parse.urlsplit(url).netloc,
                              reason=getattr(error, "reason", error))) from None

        def read() -> Iterator[bytes]:
            with answer:
                yield from answer

        return answer.status, dict(answer.headers.items()), read()

    send.lines = lines  # type: ignore[attr-defined]
    return send


# ── the credential on this machine ───────────────────────────────────────────


def default_store() -> Path:
    named = os.environ.get(ENV_STORE)
    if named:
        return Path(named)
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "launchpad" / "credentials.json"


class Store:
    """One JSON file, 0600: `{server origin: {access_token, …}}`. Written whole and
    atomically; a file that somebody else can read is made private before it is used. A
    directory this helper creates for it is 0700; one that was there already is left as
    it is — it is the person's, and the file's own mode is what protects the credential."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, Any]:
        try:
            mode = stat.S_IMODE(self.path.stat().st_mode)
            if mode & 0o077 and os.name == "posix":
                os.chmod(self.path, 0o600)
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: dict[str, Any]) -> None:
        if not self.path.parent.exists():
            self.path.parent.mkdir(parents=True, mode=0o700)
            if os.name == "posix":
                os.chmod(self.path.parent, 0o700)  # whatever the umask made of it
        temporary = self.path.with_name(self.path.name + f".{os.getpid()}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
            os.replace(temporary, self.path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def get(self, server: str) -> dict[str, Any] | None:
        entry = self._read().get(server)
        return entry if isinstance(entry, dict) and entry.get("access_token") else None

    def put(self, server: str, entry: dict[str, Any]) -> None:
        data = self._read()
        data[server] = entry
        self._write(data)

    def forget(self, server: str) -> bool:
        data = self._read()
        if server not in data:
            return False
        del data[server]
        self._write(data)
        return True


# ── the client ───────────────────────────────────────────────────────────────


def has_browser() -> bool:
    """Whether opening a page here would show it to the person at this terminal."""
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


class Client:
    def __init__(self, server: str, transport: Transport, store: Store, *,
                 browser: bool = True, expect_user: str | None = None,
                 out: Callable[[str], None] | None = None,
                 open_page: Callable[[str], bool] | None = None,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        parts = urllib.parse.urlsplit(server)
        if parts.scheme != "https" or not parts.netloc:
            raise Failure(say("not_https"))
        self.server = f"https://{parts.netloc}"
        self.transport, self.store = transport, store
        self.browser, self.expect_user = browser, expect_user
        self.out = out or (lambda text: print(text, file=sys.stderr, flush=True))
        self.open_page = open_page or (lambda url: webbrowser.open(url, new=2))
        self.sleep = sleep

    # -- one request ----------------------------------------------------------

    def _send(self, method: str, path: str, body: Any = None, *, token: str | None = None,
              timeout: float = TIMEOUT_S) -> tuple[int, dict[str, str], Any]:
        headers = {"Accept": "application/json", "User-Agent": CLIENT_NAME}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        status, answered, raw = self.transport(method, self.server + path, headers, data, timeout)
        if 300 <= status < 400:
            raise Failure(say("redirect", status=status))
        try:
            document = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            document = None
        return status, {key.lower(): value for key, value in answered.items()}, document

    @staticmethod
    def _error(status: int, headers: dict[str, str], document: Any) -> ApiError:
        code = document.get("code") if isinstance(document, dict) else None
        message = document.get("message") if isinstance(document, dict) else None
        retry = headers.get("retry-after", "")
        return ApiError(status, str(code or f"http_{status}"), str(message or ""),
                        document.get("detail") if isinstance(document, dict) else None,
                        int(retry) if retry.isdigit() else None)

    # -- pairing --------------------------------------------------------------

    def pair(self) -> dict[str, Any]:
        """Ask for a credential, have the person confirm it, keep it. Returns the entry."""
        status, headers, opened = self._send("POST", "/v1/auth/pairings", {
            "client_name": CLIENT_NAME, "client_host": socket.gethostname()[:128]})
        if (status == 422 and isinstance(opened, dict)
                and isinstance(opened.get("detail"), dict)
                and opened["detail"].get("field") == "client_host"):
            # The console does not take this machine's name — it reads like a chat bot's
            # (my-bot, robotics-lab) or holds letters the console does not show. A person
            # cannot always rename a machine: pair without saying where the program runs.
            status, headers, opened = self._send("POST", "/v1/auth/pairings", {
                "client_name": CLIENT_NAME})
        if status != 200 or not isinstance(opened, dict):
            raise self._error(status, headers, opened)
        self.out(say("pair_intro", minutes=max(1, int(opened["expires_in"]) // 60)))
        self.out(say("pair_url", url=opened["verification_uri"]))
        self.out(say("pair_code", code=opened["user_code"]))
        shown = False
        if self.browser and str(opened["verification_uri_complete"]).startswith("https://"):
            try:
                shown = bool(self.open_page(opened["verification_uri_complete"]))
            except Exception:  # noqa: BLE001 — no browser is not an error: the code is printed
                shown = False
        self.out(say("pair_opened") if shown else say("pair_manual"))
        self.out(say("pair_waiting"))
        interval = max(1, int(opened.get("interval", 3)))
        deadline = time.monotonic() + int(opened["expires_in"])
        while True:
            self.sleep(interval)
            status, headers, answer = self._send(
                "POST", "/v1/auth/pairings/token", {"device_code": opened["device_code"]})
            if status == 200 and isinstance(answer, dict) and answer.get("access_token"):
                break
            if status == 202:
                interval = max(1, int((answer or {}).get("interval", interval)))
            elif status == 429:
                interval = max(interval, int(headers.get("retry-after", interval) or interval))
            elif status == 410:
                code = (answer or {}).get("code")
                raise Failure(say("pair_denied" if code == "pairing.denied" else "pair_expired"))
            else:
                raise self._error(status, headers, answer)
            if time.monotonic() > deadline:
                raise Failure(say("pair_expired"))
        token = str(answer["access_token"])
        if self.expect_user and answer.get("username") != self.expect_user:
            # somebody else confirmed the code: do not work as them, and do not leave the
            # credential lying around on the server either
            self._send("POST", "/v1/auth/logout", token=token)
            raise Failure(say("pair_wrong_user", got=answer.get("username"), want=self.expect_user))
        entry = {
            "access_token": token,
            "username": answer.get("username"),
            "workspace_id": answer.get("workspace_id"),
            "expires_at": answer.get("expires_at"),
            "credential_id": answer.get("credential_id"),
        }
        try:
            self.store.put(self.server, entry)
        except OSError as error:
            # it cannot be kept here: do not leave a credential nobody holds on the server
            self._send("POST", "/v1/auth/logout", token=token)
            raise Failure(say("store_failed", path=self.store.path, reason=error)) from None
        self.out(say("pair_done", user=entry["username"], workspace=entry["workspace_id"],
                     expires=entry["expires_at"],
                     idle=max(1, int(answer.get("idle_seconds", 0)) // 86400)))
        self.out(say("stored_at", path=self.store.path))
        return entry

    def _token(self) -> str:
        entry = self.store.get(self.server) or self.pair()
        return str(entry["access_token"])

    # -- calls ----------------------------------------------------------------

    def call(self, method: str, path: str, body: Any = None, *,
             timeout: float = TIMEOUT_S) -> Any:
        """One API call as the paired person; a credential that is over is replaced by
        pairing again — once."""
        for attempt in (1, 2):
            status, headers, document = self._send(method, path, body, token=self._token(),
                                                   timeout=timeout)
            if status < 300:
                return document
            error = self._error(status, headers, document)
            if status == 401 and error.code in PAIR_AGAIN and attempt == 1:
                self.store.forget(self.server)
                continue
            if status == 429:
                raise Failure(say("rate_limited", seconds=error.retry_after or 60))
            raise error
        raise AssertionError("unreachable")

    def stream(self, agent_id: str, body: dict[str, Any]) -> Iterator[tuple[str, Any]]:
        """`POST /v1/agents/{id}/invoke-stream`: yields `(event, data)` pairs as they
        arrive (a transport without `lines` — a test's — hands the whole answer at once)."""
        path = f"/v1/agents/{urllib.parse.quote(agent_id, safe='')}/invoke-stream"
        payload = json.dumps(body).encode("utf-8")
        for attempt in (1, 2):
            headers = {"Accept": "text/event-stream", "Content-Type": "application/json",
                       "User-Agent": CLIENT_NAME, "Authorization": f"Bearer {self._token()}"}
            line_reader = getattr(self.transport, "lines", None)
            if line_reader is not None:
                status, answered, chunks = line_reader(
                    "POST", self.server + path, headers, payload, INVOKE_TIMEOUT_S)
            else:
                status, answered, raw = self.transport(
                    "POST", self.server + path, headers, payload, INVOKE_TIMEOUT_S)
                chunks = iter(raw.splitlines(keepends=True))
            lowered = {key.lower(): value for key, value in answered.items()}
            if 300 <= status < 400:
                raise Failure(say("redirect", status=status))
            if status >= 400:
                try:
                    document = json.loads(b"".join(chunks).decode("utf-8"))
                except ValueError:
                    document = None
                error = self._error(status, lowered, document)
                if status == 401 and error.code in PAIR_AGAIN and attempt == 1:
                    self.store.forget(self.server)
                    continue
                if status == 429:
                    raise Failure(say("rate_limited", seconds=error.retry_after or 60))
                raise error
            event = "message"
            for chunk in chunks:
                line = chunk.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:"):
                    try:
                        yield event, json.loads(line[5:].strip())
                    except ValueError:
                        yield event, line[5:].strip()
            return

    def logout(self) -> bool:
        """Give the credential back and forget it here."""
        entry = self.store.get(self.server)
        if entry is None:
            return False
        try:
            self._send("POST", "/v1/auth/logout", token=str(entry["access_token"]))
        finally:
            self.store.forget(self.server)
        return True


# ── the command line ─────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lpapi", description="Call Launchpad agents as yourself (pairs on first use).")
    parser.add_argument("--server", default=os.environ.get(ENV_SERVER),
                        help="the console's address, https://host[:port] (or LPAPI_SERVER)")
    parser.add_argument("--ca-file", default=os.environ.get(ENV_CA_FILE),
                        help="the console's certificate authority (PEM), when it is not a "
                             "public one (or LPAPI_CA_FILE)")
    parser.add_argument("--no-browser", action="store_true",
                        help="never open a browser: print the address and the code")
    parser.add_argument("--expect-user", metavar="NAME",
                        help="refuse a credential confirmed by any other account")
    parser.add_argument("--credentials", metavar="PATH", default=None,
                        help="where the credential is kept (default: "
                             "~/.config/launchpad/credentials.json, or LPAPI_CREDENTIALS)")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="pair now, replacing a kept credential")
    commands.add_parser("logout", help="give the credential back and remove it from this machine")
    commands.add_parser("whoami", help="which account and workspace the credential stands for")
    commands.add_parser("agents", help="list the agents you may call")
    invoke = commands.add_parser("invoke", help="ask an agent")
    invoke.add_argument("agent_id")
    invoke.add_argument("prompt")
    invoke.add_argument("--session", help="continue this session (the id an earlier call printed)")
    invoke.add_argument("--stream", action="store_true", help="print the answer as it arrives")
    invoke.add_argument("--json", action="store_true", help="print the whole answer as JSON")
    return parser


def run(argv: list[str], *, transport: Transport | None = None,
        client_options: dict[str, Any] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.server:
        raise Failure(say("need_server"))
    if not str(args.server).startswith("https://"):
        raise Failure(say("not_https"))
    if args.ca_file and not Path(args.ca_file).is_file():
        raise Failure(f"--ca-file: {args.ca_file}: no such file")
    store = Store(Path(args.credentials) if args.credentials else default_store())
    client = Client(
        args.server, transport or https_transport(args.ca_file), store,
        browser=not args.no_browser and has_browser(), expect_user=args.expect_user,
        **(client_options or {}))
    if args.command == "login":
        client.store.forget(client.server)
        client.pair()
    elif args.command == "logout":
        client.out(say("logged_out") if client.logout() else say("no_credential"))
    elif args.command == "whoami":
        who = client.call("GET", "/v1/me")
        print(say("whoami", user=who.get("username"), role=who.get("role"),
                  workspace=who.get("workspace_id"), expires=who.get("expires_at"),
                  idle=who.get("idle_expires_at")))
    elif args.command == "agents":
        for agent in client.call("GET", "/v1/agents")["agents"]:
            print(f"{agent['id']}\t{agent['name']}\t{agent.get('method', '')}")
    elif args.command == "invoke":
        body: dict[str, Any] = {"prompt": args.prompt}
        if args.session:
            body["session_id"] = args.session
        if args.stream:
            for event, data in client.stream(args.agent_id, body):
                if event == "delta" and isinstance(data, dict):
                    print(data.get("text", ""), end="", flush=True)
                elif event == "meta" and isinstance(data, dict):
                    print(f"session: {data.get('session_id')}", file=sys.stderr)
                elif event == "error" and isinstance(data, dict):
                    raise Failure(say("error", code=data.get("code"), message=data.get("message")))
            print()
        else:
            path = f"/v1/agents/{urllib.parse.quote(args.agent_id, safe='')}/invoke"
            answer = client.call("POST", path, body, timeout=INVOKE_TIMEOUT_S)
            if args.json:
                print(json.dumps(answer, ensure_ascii=False, indent=2))
            else:
                print(answer.get("text", ""))
                print(f"session: {answer.get('session_id')}", file=sys.stderr)
    return 0


def main() -> int:
    try:
        return run(sys.argv[1:])
    except Failure as failure:
        print(str(failure), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
