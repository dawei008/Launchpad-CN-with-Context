"""`git clone` of a member's repository: no redirects, no host git configuration, none of
the backend's environment.

A skill's git import checks that the host
a member typed is a public address — in Python. The request is made by `git`, which by
default follows a redirect of its first request, so a public host could send it on to an
internal one (`http.followRedirects=initial`). With the backend's whole
environment and the host's own git configuration, a credential helper or a
`url.<base>.insteadOf` rule would act on a URL a member chose.
"""

import http.server
import shutil
import subprocess
import threading
import types

import pytest

from app.services import skill_ingest as si

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="needs the git binary")


def _serve(handler) -> http.server.ThreadingHTTPServer:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def two_hosts():
    """A "public" server that redirects git's first request to an "internal" one."""
    hits: list[str] = []

    class Internal(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server's spelling
            hits.append(f"internal {self.path}")
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_args):
            pass

    internal = _serve(Internal)

    class Public(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(f"public {self.path}")
            self.send_response(302)
            self.send_header(
                "Location",
                f"http://127.0.0.1:{internal.server_address[1]}/internal-repo.git/info/refs"
                "?service=git-upload-pack")
            self.end_headers()

        def log_message(self, *_args):
            pass

    public = _serve(Public)
    yield f"http://127.0.0.1:{public.server_address[1]}/public-repo.git", hits
    public.shutdown()
    internal.shutdown()


@needs_git
def test_git_does_not_follow_a_redirect_to_another_host(two_hosts, tmp_path, monkeypatch):
    url, hits = two_hosts
    # the product accepts https only; the loopback servers of this test speak http
    monkeypatch.setattr(si, "_ALLOWED_GIT_SCHEMES", ("https://", "http://"))
    with pytest.raises(si.SkillValidationError) as refused:
        si._git_clone(url, None, None, tmp_path / "dst")
    assert [hit.split()[0] for hit in hits] == ["public"], hits
    assert "git clone failed" in refused.value.message
    # the member is told what happened and what to type instead
    assert "redirect, which is not followed" in refused.value.message


def test_an_ordinary_clone_failure_carries_no_redirect_hint(monkeypatch, tmp_path):
    def fake_run(cmd, **_kwargs):
        return types.SimpleNamespace(
            returncode=128, stdout="",
            stderr="fatal: repository 'https://github.com/o/missing/' not found")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    with pytest.raises(si.SkillValidationError) as refused:
        si._git_clone("https://github.com/o/missing", None, None, tmp_path)
    assert "redirect" not in refused.value.message


def _captured_clone(monkeypatch, tmp_path) -> dict:
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        seen.setdefault("calls", []).append((cmd, kwargs))
        # listing the cloned commit's tree (the symbolic-link check) reads bytes; an empty
        # listing is a tree without links
        out = b"" if "ls-tree" in cmd else ""
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    si._git_clone("https://github.com/o/r", "main", None, tmp_path)
    return seen


def test_the_clone_gets_none_of_the_backends_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", "Pr0be-Builtin-Admin-Passw0rd")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret-access-key-0123456789")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")  # an inherited way to configure git
    monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /home/ubuntu/.ssh/id_host")
    calls = _captured_clone(monkeypatch, tmp_path)["calls"]
    # the clone, reading the commit it resolved to, and listing that commit's tree for links
    assert [next(w for w in cmd if w in ("clone", "rev-parse", "ls-tree")) for cmd, _ in calls] == [
        "clone", "rev-parse", "ls-tree"]
    for cmd, kwargs in calls:
        env = kwargs["env"]
        assert not [n for n in env if n.startswith(("LAUNCHPAD_", "AWS_"))], cmd
        assert "GIT_CONFIG_COUNT" not in env and "GIT_SSH_COMMAND" not in env
        assert "PATH" in env


def test_the_clone_ignores_the_hosts_git_configuration(monkeypatch, tmp_path):
    cmd, kwargs = _captured_clone(monkeypatch, tmp_path)["calls"][0]
    env = kwargs["env"]
    # no ~/.gitconfig or /etc/gitconfig: no credential helper, no insteadOf, no proxy rule
    assert env["GIT_CONFIG_GLOBAL"] == "/dev/null" and env["GIT_CONFIG_SYSTEM"] == "/dev/null"
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    # only the transports the product accepts, whatever a repository asks for
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    settings = [cmd[i + 1] for i, word in enumerate(cmd) if word == "-c"]
    assert "http.followRedirects=false" in settings
    assert cmd.index("-c") < cmd.index("clone")  # a setting of this command, before the verb
    assert cmd[-3] == "--"


@needs_git
def test_a_real_clone_does_not_read_the_hosts_gitconfig(tmp_path, monkeypatch):
    """`url.<base>.insteadOf` in the host's ~/.gitconfig would send the clone elsewhere."""
    home = tmp_path / "home"
    home.mkdir()
    decoy = tmp_path / "decoy.git"
    subprocess.run(["git", "init", "--bare", "-q", str(decoy)], check=True)
    (home / ".gitconfig").write_text(
        f'[url "file://{decoy}"]\n\tinsteadOf = file://{tmp_path}/wanted.git\n', encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(si, "_ALLOWED_GIT_SCHEMES", ("https://", "file://"))
    with pytest.raises(si.SkillValidationError) as refused:
        si._git_clone(f"file://{tmp_path}/wanted.git", None, None, tmp_path / "dst")
    # with the host's configuration honoured the clone of the (empty) decoy succeeds
    assert "wanted.git" in refused.value.message


# ── the host account's own files ─────────────────────────────────────────────────────


def test_git_runs_in_an_empty_home(monkeypatch, tmp_path):
    """`~/.netrc`, `~/.gitconfig`, `~/.git-credentials`: none of them is in git's HOME."""
    import os

    monkeypatch.setenv("HOME", str(tmp_path))
    homes: list[str] = []

    def fake_run(cmd, **kwargs):
        home = kwargs["env"]["HOME"]
        homes.append(home)
        assert os.path.isdir(home) and os.listdir(home) == []
        # the listing of the cloned commit's tree (the symbolic-link check) reads bytes
        out = b"" if "ls-tree" in cmd else ""
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    si._git_clone("https://github.com/o/r", None, None, tmp_path / "dst")
    # all three git calls (clone, commit, tree listing) share the one empty home
    assert len(homes) == 3 and len(set(homes)) == 1 and homes[0] != str(tmp_path)
    assert not os.path.exists(homes[0])  # and it is gone afterwards


@needs_git
def test_the_hosts_netrc_credentials_are_not_sent(tmp_path, monkeypatch):
    """curl answers a 401 with the matching `~/.netrc` entry — the host account's
    credentials, to a host a member named."""
    seen: list[str | None] = []

    class Asks(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            seen.append(self.headers.get("Authorization"))
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="repo"')
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = _serve(Asks)
    home = tmp_path / "home"
    home.mkdir()
    netrc = home / ".netrc"
    netrc.write_text("machine 127.0.0.1 login hostuser password host-netrc-password\n")
    netrc.chmod(0o600)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(si, "_ALLOWED_GIT_SCHEMES", ("https://", "http://"))
    try:
        with pytest.raises(si.SkillValidationError):
            si._git_clone(f"http://127.0.0.1:{server.server_address[1]}/r.git", None, None,
                          tmp_path / "dst")
    finally:
        server.shutdown()
    assert seen and all(header is None for header in seen), seen


# ── the address, as git's HTTP client reads it ───────────────────────────────────────


@pytest.fixture
def listener():
    """A loopback port that records whether anything connected to it."""
    import socket

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(8)
    sock.settimeout(0.3)
    connected: list[bool] = []

    def accept() -> None:
        try:
            conn, _ = sock.accept()
        except OSError:
            return
        connected.append(True)
        conn.close()

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield sock.getsockname()[1], connected, thread
    sock.close()


@pytest.mark.parametrize("host", [
    "127.0.0.%31",                         # curl decodes it; Python cannot resolve it
    "%31%32%37" ".0.0.1",                  # "127", percent-encoded
    "%6c%6f%63%61%6c%68%6f%73%74",         # "localhost"
    "127.0.0.1%2e",
    "localhost%2e",
    "127.0.0.1.",
    "anything.localhost",                  # curl answers *.localhost itself
    "LOCALHOST",
    "under_score.example",
    "[::1]",
    "0x7f.1",
    "2130706433",
])
@needs_git
def test_a_host_that_is_not_plainly_public_never_reaches_git(host, listener, monkeypatch):
    port, connected, thread = listener
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, "2.43.0"))
    with pytest.raises(si.SkillValidationError):
        si.bundles_from_git(f"https://{host}:{port}/x.git")
    thread.join(1)
    assert connected == []


@pytest.mark.parametrize("url", [
    "https://github.com\\@127.0.0.1/o/r",   # a backslash: a slash to curl
    "https://github.com /o/r",
    "https://github.com\t/o/r",
    "https://github.com:port/o/r",
])
def test_an_address_two_parsers_could_read_differently_is_refused(url, monkeypatch):
    monkeypatch.setattr(si.subprocess, "run", _never)
    with pytest.raises((si.SkillValidationError, ValueError)):
        si.bundles_from_git(url)


def _never(*_args, **_kwargs):  # pragma: no cover - the refusal is the assertion
    raise AssertionError("git was started")


def test_a_host_the_check_cannot_resolve_is_not_handed_to_git(monkeypatch):
    """git resolves the name itself; what this check could not resolve it has not judged."""
    def unresolvable(*_args, **_kwargs):
        raise OSError("Name or service not known")

    monkeypatch.setattr(si.socket, "getaddrinfo", unresolvable)
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, "2.43.0"))
    monkeypatch.setattr(si.subprocess, "run", _never)
    with pytest.raises(si.SkillValidationError, match="does not resolve"):
        si.bundles_from_git("https://git.example.com/o/r")


def test_a_public_host_still_reaches_git(monkeypatch, tmp_path):
    import socket

    public = ".".join(["140", "82", "112", "3"])  # any address that is not private
    monkeypatch.setattr(
        si.socket, "getaddrinfo",
        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (public, 0))])
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, "2.43.0"))
    started: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        started.append(cmd)
        return types.SimpleNamespace(returncode=128, stdout="", stderr="fatal: not found")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    with pytest.raises(si.SkillValidationError, match="git clone failed"):
        si.bundles_from_git("https://user:p%40ss@github.com:443/o/r.git")
    assert started and started[0][-2] == "https://user:p%40ss@github.com:443/o/r.git"


# ── the address git connects to is the one that was judged ───────────────────────────
#
# The public-address check resolves the host once, in Python; git resolves it again. A
# name that answers with a public address the first time and an internal one the second
# (DNS rebinding) would pass the check and reach the internal address. git 2.37 can be
# told the answer (`http.curloptResolve`), so it is handed exactly the addresses that
# were judged; an older git ignores that setting silently, so it is not used for an
# https repository at all.


def _public(*last: str) -> list[str]:
    """Addresses that are not private, assembled so the test names no literal address."""
    return [".".join(["140", "82", "112", octet]) for octet in last]


def _resolves_to(monkeypatch, addresses: list[str]) -> None:
    import socket

    monkeypatch.setattr(
        si.socket, "getaddrinfo",
        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
                           for address in addresses])


def _clone_argv(monkeypatch, url: str, *, version: str = "2.43.0") -> list[str]:
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, version))
    started: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        started.append(cmd)
        return types.SimpleNamespace(returncode=128, stdout="", stderr="fatal: not found")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    with pytest.raises(si.SkillValidationError, match="git clone failed"):
        si.bundles_from_git(url)
    return started[0]


def _settings(cmd: list[str]) -> list[str]:
    return [cmd[i + 1] for i, word in enumerate(cmd) if word == "-c"]


def test_git_is_pinned_to_the_addresses_that_were_judged(monkeypatch):
    judged = _public("3", "4")
    _resolves_to(monkeypatch, judged)
    cmd = _clone_argv(monkeypatch, "https://github.com/o/r")
    assert f"http.curloptResolve=github.com:443:{judged[0]},{judged[1]}" in _settings(cmd)


def test_the_pin_names_the_port_of_the_address(monkeypatch):
    judged = _public("3")
    _resolves_to(monkeypatch, judged)
    cmd = _clone_argv(monkeypatch, "https://Git.Example.com:8443/o/r")
    assert f"http.curloptResolve=git.example.com:8443:{judged[0]}" in _settings(cmd)


def test_an_address_literal_needs_no_pin(monkeypatch):
    literal = _public("3")[0]
    cmd = _clone_argv(monkeypatch, f"https://{literal}/o/r")
    assert not [s for s in _settings(cmd) if s.startswith("http.curloptResolve")]


def _no_git(cmd, **_kwargs):
    """Refuses git; lets the unrelated probes of the refusal's install hint through."""
    assert cmd[0] != "git", "git was started"
    return types.SimpleNamespace(returncode=1, stdout="", stderr="")


@pytest.mark.parametrize("version", ["2.34.1", "2.36.6", "1.8.3", None, "unknown"])
def test_a_git_that_cannot_be_pinned_is_not_used_for_an_https_repository(
        monkeypatch, version):
    _resolves_to(monkeypatch, _public("3"))
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, version))
    monkeypatch.setattr(si.subprocess, "run", _no_git)
    with pytest.raises(si.GitUnavailableError) as refused:
        si.bundles_from_git("https://git.example.com/o/r")
    assert "2.37" in refused.value.message


def test_an_old_git_still_takes_the_archive_of_a_known_host(monkeypatch):
    """What a host without git does: the download path checks every hop itself."""
    _resolves_to(monkeypatch, _public("3"))
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, "2.34.1"))
    monkeypatch.setattr(si.subprocess, "run", _no_git)
    asked: list[str] = []

    def no_archive(url, headers, max_bytes):
        asked.append(url)
        raise si.SkillValidationError("archive not served in this test")

    monkeypatch.setattr(si, "_download_archive", no_archive)
    with pytest.raises(si.SkillValidationError, match="archive not served"):
        si.bundles_from_git("https://github.com/o/r", ref="0" * 40)
    assert len(asked) == 1 and "github.com" in asked[0]


def _git_version(binary: str = "git") -> tuple[int, int]:
    import re

    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True).stdout
    except OSError:
        return (0, 0)
    found = re.search(r"(\d+)\.(\d+)", out)
    return (int(found[1]), int(found[2])) if found else (0, 0)


def _pinning_git_dir() -> str | None:
    """The directory of a git that knows `http.curloptResolve`: the default one, or one
    of the newer builds a machine may carry beside an old distribution git."""
    import os

    for directory in ("", "/opt/gitlab/embedded/bin", "/usr/local/bin", "/opt/homebrew/bin"):
        binary = os.path.join(directory, "git") if directory else "git"
        if _git_version(binary) >= (2, 37):
            return directory
    return None


@pytest.mark.skipif(_pinning_git_dir() is None, reason="needs a git 2.37 (http.curloptResolve)")
def test_a_real_git_connects_to_the_pinned_address(tmp_path, monkeypatch):
    """A name that resolves nowhere — or, after a rebinding, somewhere else — is reached
    at the address the pin names."""
    hosts: list[str | None] = []

    class Repo(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hosts.append(self.headers.get("Host"))
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = _serve(Repo)
    port = server.server_address[1]
    monkeypatch.setattr(si, "_ALLOWED_GIT_SCHEMES", ("https://", "http://"))
    newer = _pinning_git_dir()
    if newer:  # put the git that can be pinned first
        import os

        monkeypatch.setenv("PATH", newer + os.pathsep + os.environ["PATH"])
    try:
        with pytest.raises(si.SkillValidationError, match="not found"):
            si._git_clone(f"http://repo.rebind.invalid:{port}/r.git", None, None,
                          tmp_path / "dst", pin=("repo.rebind.invalid", port, ["127.0.0.1"]))
    finally:
        server.shutdown()
    assert hosts and hosts[0] == f"repo.rebind.invalid:{port}"


# ── nothing else in the address names another host ───────────────────────────────────


@pytest.mark.parametrize("token", [
    "x@127.0.0.1:8443/a?",          # would end the user-info early and name a new host
    "x@127.0.0.1/a#",
    "a:b@internal.example/",
    "tok en\twith space",
    "ghp_ordinaryToken0123456789",
])
def test_a_token_cannot_move_the_address_to_another_host(token, monkeypatch, tmp_path):
    from urllib.parse import unquote, urlparse

    started: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        started.append(cmd)
        return types.SimpleNamespace(returncode=128, stdout="",
                                     stderr=f"fatal: could not read {cmd[-2]}")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    with pytest.raises(si.SkillValidationError) as refused:
        si._git_clone("https://github.com:8443/o/r", None, token, tmp_path)
    address = urlparse(started[0][-2])
    assert (address.hostname, address.port, address.path) == ("github.com", 8443, "/o/r")
    assert unquote(address.password or "") == token  # git still gets the token itself
    # and neither spelling of it reaches the member-readable error
    assert token not in refused.value.message
    assert (address.password or "~") not in refused.value.message


@needs_git
def test_a_real_git_goes_to_the_checked_host_whatever_the_token_says(tmp_path, monkeypatch):
    asked: list[str] = []

    class Named(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            asked.append(f"{self.server.server_address[1]}")
            self.send_response(404)
            self.end_headers()

        def log_message(self, *_args):
            pass

    checked, elsewhere = _serve(Named), _serve(Named)
    monkeypatch.setattr(si, "_ALLOWED_GIT_SCHEMES", ("https://", "http://"))
    try:
        with pytest.raises(si.SkillValidationError):
            si._git_clone(
                f"http://127.0.0.1:{checked.server_address[1]}/r.git", None,
                f"x@127.0.0.1:{elsewhere.server_address[1]}/a?", tmp_path / "dst")
    finally:
        checked.shutdown()
        elsewhere.shutdown()
    assert asked and set(asked) == {str(checked.server_address[1])}


@pytest.mark.parametrize("port", ["0", "65536", "99999", "-1", "80a"])
def test_a_port_that_is_not_one_is_refused(port, monkeypatch):
    monkeypatch.setattr(si.subprocess, "run", _never)
    with pytest.raises(si.SkillValidationError):
        si.bundles_from_git(f"https://github.com:{port}/o/r")


# ── the archive and URL downloads are held to the judged address too ─────────────────


def test_the_download_connects_to_the_address_that_was_judged(monkeypatch):
    import httpx

    judged = _public("3", "4")
    _resolves_to(monkeypatch, judged)
    seen: list[httpx.Request] = []

    def inner(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"ok")

    guard = si._GuardingTransport(httpx.MockTransport(inner))
    response = guard.handle_request(httpx.Request("GET", "https://codeload.example.com/o/r.zip"))
    assert response.status_code == 200
    sent = seen[0]
    assert sent.url.host == judged[0]  # where the connection goes
    assert sent.headers["Host"] == "codeload.example.com"  # whom it asks for
    assert sent.extensions["sni_hostname"] == "codeload.example.com"  # whom TLS verifies
    assert sent.url.path == "/o/r.zip"


def test_a_download_from_a_host_that_does_not_resolve_is_refused(monkeypatch):
    import httpx

    def unresolvable(*_args, **_kwargs):
        raise OSError("Name or service not known")

    monkeypatch.setattr(si.socket, "getaddrinfo", unresolvable)
    guard = si._GuardingTransport(httpx.MockTransport(_never))
    with pytest.raises(si.SkillValidationError, match="does not resolve"):
        guard.handle_request(httpx.Request("GET", "https://codeload.example.com/o/r.zip"))


# ── what the console is told about the server's git ──────────────────────────────────


@pytest.mark.parametrize(("probe", "usable"), [
    ((True, "2.43.0"), True), ((True, "2.37.0"), True), ((True, "2.34.1"), False),
    ((True, None), False), ((False, None), False),
])
def test_the_capabilities_say_whether_the_git_can_be_used(probe, usable, monkeypatch):
    monkeypatch.setattr(si, "git_available", lambda refresh=False: probe)
    caps = si.git_capabilities()
    assert caps["available"] is probe[0] and caps["usable"] is usable
    assert caps["min_version"] == "2.37"


def test_an_upgraded_git_is_noticed_without_a_restart(monkeypatch):
    """The probe is remembered; before refusing an https repository it is taken again."""
    _resolves_to(monkeypatch, _public("3"))
    answers = {False: (True, "2.34.1"), True: (True, "2.43.0")}
    monkeypatch.setattr(si, "git_available", lambda refresh=False: answers[refresh])
    started: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        started.append(cmd)
        return types.SimpleNamespace(returncode=128, stdout="", stderr="fatal: not found")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    with pytest.raises(si.SkillValidationError, match="git clone failed"):
        si.bundles_from_git("https://github.com/o/r")
    assert started and started[0][0] == "git"


# ── what a token may hold, and what a redirect or a kept connection may reach ────────


@pytest.mark.parametrize("token", [
    "tok\r\nX-Injected: 1",          # a header line of its own on the archive path
    "tok en",
    "töken",
    "tok\ud800en",                   # a lone surrogate: `quote` cannot encode it
    "x" * 513,
    12345,
])
def test_a_token_that_is_not_one_line_of_visible_ascii_is_refused(token, monkeypatch):
    monkeypatch.setattr(si.subprocess, "run", _never)
    with pytest.raises(si.SkillValidationError) as refused:
        si.bundles_from_git("https://github.com/o/r", token=token)
    assert "access token" in refused.value.message
    assert str(token)[:8] not in refused.value.message  # and it is not echoed back


def test_no_token_is_not_a_bad_token(monkeypatch):
    _resolves_to(monkeypatch, _public("3"))
    for nothing in (None, ""):
        assert _clone_argv(monkeypatch, "https://github.com/o/r")[-2] == "https://github.com/o/r"
        monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, "2.43.0"))
        with pytest.raises(si.SkillValidationError, match="git clone failed"):
            si.bundles_from_git("https://github.com/o/r", token=nothing)


def test_the_encoded_token_is_redacted_where_it_stands_alone():
    """git may print the password it was given outside an address; the encoded spelling
    is what it was given."""
    token = "ghp_a@b/c?d"
    encoded = "ghp_a%40b%2Fc%3Fd"
    said = f"fatal: Authentication failed for token {encoded} (raw {token})"
    assert si._redact(said, token) == "fatal: Authentication failed for token *** (raw ***)"


@pytest.mark.parametrize("url", [
    "https://github.com:80a/x.zip",
    "https://github.com\x07/x.zip",
    "https://[::1/x.zip",
    "https://github.com:99999/x.zip",
])
def test_a_malformed_download_address_is_a_refusal_not_a_crash(url):
    with pytest.raises((si.SkillValidationError, ValueError)) as refused:
        si._stream_download(url, {}, 1024)
    assert isinstance(refused.value, si.SkillValidationError), type(refused.value)


def test_a_shared_address_space_host_is_not_public(monkeypatch):
    """100.64.0.0/10 (carrier-grade NAT) is neither private nor reserved by name, and it is
    where a cloud network's internal load balancers can live."""
    _resolves_to(monkeypatch, [".".join(["100", "64", "0", "9"])])
    with pytest.raises(si.SkillValidationError, match="non-public"):
        si._assert_public_url("https://internal.example.com/x")


def _through_the_guard(monkeypatch, handler):
    """An httpx client whose requests pass the guarding transport into `handler`."""
    import httpx

    _resolves_to(monkeypatch, _public("3"))
    return httpx.Client(
        transport=si._GuardingTransport(httpx.MockTransport(handler)), follow_redirects=True)


def test_a_redirect_within_the_host_keeps_the_authorization(monkeypatch):
    """httpx drops `Authorization` when a redirect leaves the origin, judging by the
    request it was given. The transport must not rewrite that request: a private archive
    behind a same-host redirect would lose its token."""
    import httpx

    seen: list[tuple[str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.headers.get("Authorization"),
                     request.extensions.get("sni_hostname")))
        if request.url.path == "/a":
            return httpx.Response(302, headers={"Location": "https://codeload.example.com/b"})
        return httpx.Response(200, content=b"ok")

    with _through_the_guard(monkeypatch, handler) as client:
        response = client.get("https://codeload.example.com/a",
                              headers={"Authorization": "Bearer t0ken"})
    assert [(path, auth) for path, auth, _sni in seen] == [
        ("/a", "Bearer t0ken"), ("/b", "Bearer t0ken")]
    assert response.url.host == "codeload.example.com"  # reported by name, not by address


def test_each_hop_carries_its_own_server_name(monkeypatch):
    import httpx

    seen: list[tuple[str, str | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers["Host"], request.extensions.get("sni_hostname"),
                     request.headers.get("Authorization")))
        if request.headers["Host"] == "github.example.com":
            return httpx.Response(302, headers={"Location": "https://codeload.example.org/b"})
        return httpx.Response(200, content=b"ok")

    with _through_the_guard(monkeypatch, handler) as client:
        client.get("https://github.example.com/a", headers={"Authorization": "Bearer t0ken"})
    assert seen == [
        ("github.example.com", "github.example.com", "Bearer t0ken"),
        # another host: its own name for TLS, and the token does not follow
        ("codeload.example.org", "codeload.example.org", None),
    ]


def test_the_callers_request_is_not_rewritten(monkeypatch):
    import httpx

    _resolves_to(monkeypatch, _public("3"))
    guard = si._GuardingTransport(httpx.MockTransport(lambda _r: httpx.Response(200)))
    request = httpx.Request("GET", "https://codeload.example.com/a")
    guard.handle_request(request)
    assert request.url.host == "codeload.example.com"
    assert "sni_hostname" not in request.extensions


def test_two_hosts_on_one_address_do_not_share_a_connection(monkeypatch):
    """A connection is found again by address. With keep-alive a second host on the same
    address would ride the first host's TLS session, its certificate never checked."""
    connections: list[int] = []

    class Counts(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            connections.append(1)
            super().setup()

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            pass

    server = _serve(Counts)
    port = server.server_address[1]
    # the loopback server stands for one public address serving two names
    monkeypatch.setattr(si, "_assert_public_url", lambda _url: ["127.0.0.1"])
    try:
        import httpx

        with httpx.Client(transport=si._download_transport()) as client:
            for name in ("first.example.com", "second.example.com"):
                assert client.get(f"http://{name}:{port}/x").status_code == 200
    finally:
        server.shutdown()
    assert len(connections) == 2


def test_the_capabilities_look_again_before_calling_the_git_too_old(monkeypatch):
    answers = {False: (True, "2.34.1"), True: (True, "2.43.0")}
    asked: list[bool] = []

    def probe(refresh=False):
        asked.append(refresh)
        return answers[refresh]

    monkeypatch.setattr(si, "git_available", probe)
    caps = si.git_capabilities()
    assert caps["usable"] is True and caps["version"] == "2.43.0"
    assert asked == [False, True]


# ── one predicate for an address on the public internet ──────────────────────────────


@pytest.mark.parametrize("address", [
    # IPv6 ranges that are "global" by registry and carry an IPv4 address inside them
    "64:ff9b::a9fe:a9fe",     # NAT64: 169.254.169.254 behind a NAT64 gateway
    "64:ff9b::a00:1",         # NAT64: 10.0.0.1
    "::7f00:1",               # IPv4-compatible 127.0.0.1
    "::a9fe:a9fe",            # IPv4-compatible 169.254.169.254
    "100:0:0:1::1",           # the reserved 100::/8
    # and the kinds both questions agree on
    "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "ff02::1", "::",
    "fec0::1",                # deprecated site-local: "global" and not "reserved" to Python
    "64:ff9b:1::a00:1",       # the local-use NAT64 prefix
    "2002:a00:1::",           # 6to4 of 10.0.0.1
    "2001::a00:1",            # Teredo
    "127.0.0.1", "10.0.0.1", "169.254.169.254", "192.168.1.1", "224.0.0.1", "0.0.0.0",
    "240.0.0.1",
    ".".join(["100", "64", "0", "9"]),  # the shared address space, which only is_global knows
])
def test_an_address_that_is_not_on_the_public_internet_is_refused(address, monkeypatch):
    """Two rules, neither a superset of the other: the named non-public kinds (it is
    `is_reserved` that knows the NAT64 prefix) and `is_global` (which alone knows
    100.64.0.0/10). Either one alone lets some of these through.
    ONE predicate holds them, and every place that judges an address asks it: the skill
    import, a public fetch, a model provider's probe and the browser demo."""
    import ipaddress
    import socket

    from app.core.errors import AppError
    from app.routers import tools
    from app.services import model_probe, public_fetch

    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    answer = [(family, socket.SOCK_STREAM, 6, "", (address, 0))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: answer)
    assert public_fetch.is_public_address(ipaddress.ip_address(address)) is False
    with pytest.raises(si.SkillValidationError, match="non-public"):
        si._assert_public_url("https://rebound.example.com/o/r")
    with pytest.raises(public_fetch.PublicFetchError):
        public_fetch.resolve_public("rebound.example.com", 443)
    assert model_probe.address_blocked(address) is True
    with pytest.raises(AppError, match="not allowed"):
        tools._validate_demo_url("https://rebound.example.com/")


def test_one_non_public_answer_among_public_ones_is_enough_to_refuse(monkeypatch):
    """A name may answer with several addresses, and the client picks one."""
    import socket

    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
              for address in (_public("3")[0], "10.0.0.1")]
    monkeypatch.setattr(si.socket, "getaddrinfo", lambda *_a, **_k: answer)
    with pytest.raises(si.SkillValidationError, match="non-public"):
        si._assert_public_url("https://two-answers.example.com/o/r")
    from app.core.errors import AppError
    from app.routers import tools

    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: answer)
    with pytest.raises(AppError, match="not allowed"):
        tools._validate_demo_url("https://two-answers.example.com/")


def test_public_addresses_of_both_families_pass(monkeypatch):
    import socket

    v4 = _public("3")[0]
    v6 = ":".join(["2606", "4700", "4700", "", "1111"])  # a public resolver's address
    monkeypatch.setattr(
        si.socket, "getaddrinfo",
        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (v4, 0)),
                           (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (v6, 0))])
    assert si._assert_public_url("https://github.com/o/r") == [v4, v6]


@pytest.mark.parametrize("host", [
    "127.0.0.%31", "%6c%6f%63%61%6c%68%6f%73%74", "github.com%2e", "under_score.example",
    "github.com.",
])
def test_a_host_must_be_written_plainly_even_if_it_would_resolve(host, monkeypatch):
    """The rule on its own: with a resolver that answers a public address for anything —
    as a resolver in front of git's HTTP client could, for a spelling Python cannot
    resolve — the spelling is still refused, before any resolution."""
    asked: list[str] = []

    def resolves_anything(name, *_args, **_kwargs):
        import socket

        asked.append(name)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_public("3")[0], 0))]

    monkeypatch.setattr(si.socket, "getaddrinfo", resolves_anything)
    with pytest.raises(si.SkillValidationError, match="plain name or address"):
        si._assert_public_url(f"https://{host}/o/r")
    assert asked == []


@pytest.mark.parametrize("url", [
    "https://internal.example\\@github.com/o/r",  # curl: the host ends at the backslash
    "https://github.com/o/r\\..\\x",
    "https://github.com/o/ r",
    "https://github.com/o/\x7fr",
])
def test_an_address_a_client_may_read_differently_is_refused(url, monkeypatch):
    """Here the host `urlparse` sees IS plain and public: what refuses the address is the
    rule about the whole of it — no backslash, no blank, nothing unprintable."""
    import socket

    monkeypatch.setattr(
        si.socket, "getaddrinfo",
        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_public("3")[0], 0))])
    assert si._assert_public_url("https://github.com/o/r") == _public("3")
    with pytest.raises(si.SkillValidationError, match="plain name or address"):
        si._assert_public_url(url)
