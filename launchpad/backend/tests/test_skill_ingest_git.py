"""Git skill ingestion: shallow-clone acquire against a local repo fixture,
archive fallback when git is missing, token redaction, capability + install
helpers, and the inspect JSON git branch. No network — the clone path uses a
file:// repo built here, the fallback path monkeypatches the downloader."""

import io
import os
import shutil
import subprocess
import types
import zipfile

import pytest

from app.services import skill_ingest as si

# the suite stands in for the connection probe (`conftest.hermetic_git_host_probe`); the
# tests about the probe itself put the real one back
_REAL_CONNECTS = si._connects


@pytest.fixture(autouse=True)
def names_resolve_without_a_network(monkeypatch):
    """The public-address check resolves the host and refuses one that does not resolve.
    These tests name real hosts; they get a fixed public answer instead of a DNS query —
    address literals and `localhost` still go to the real resolver."""
    import ipaddress
    import socket

    real = socket.getaddrinfo
    public = ".".join(["140", "82", "112", "3"])  # a public address, assembled

    def resolve(host, *args, **kwargs):
        try:
            ipaddress.ip_address(str(host).strip("[]"))
        except ValueError:
            if str(host).lower() != "localhost" and "." in str(host):
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (public, 0))]
        return real(host, *args, **kwargs)

    monkeypatch.setattr(si.socket, "getaddrinfo", resolve)


def _md(name: str, description: str = "d", version: str = "0.1.0") -> str:
    return f"---\nname: {name}\ndescription: {description}\nversion: {version}\n---\n# {name}\n"


def _git(cwd, *args) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env)


def _make_repo(path, files: dict[str, str]) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    for rel, content in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")


def _archive_zip(entries: dict[str, str], wrapper: str | None = None) -> bytes:
    """Build an in-memory zip; ``wrapper`` mimics the host archive's repo-ref/ dir."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in entries.items():
            zf.writestr(f"{wrapper}/{name}" if wrapper else name, content)
    return buf.getvalue()


def _allow_file_scheme(monkeypatch) -> None:
    monkeypatch.setattr(si, "_ALLOWED_GIT_SCHEMES", ("https://", "file://"))


# ---------- clone path (local repo fixture, git present) ----------

def test_git_clone_multi_skill_discovery(tmp_path, monkeypatch):
    _allow_file_scheme(monkeypatch)
    repo = tmp_path / "repo"
    _make_repo(repo, {
        "skills/alpha/SKILL.md": _md("alpha"),
        "skills/alpha/scripts/run.py": "print(1)\n",
        "skills/beta/SKILL.md": _md("beta"),
        "README.md": "top-level, not part of any skill\n",
    })
    bundles = si.bundles_from_git(f"file://{repo}")
    try:
        assert sorted(b.name for b in bundles) == ["alpha", "beta"]
        alpha = next(b for b in bundles if b.name == "alpha")
        assert alpha.files == ["SKILL.md", "scripts/run.py"]  # .git dropped, README excluded
        assert alpha.source.kind == "git"
        assert alpha.source.subdir == "skills/alpha"
        assert alpha.source.url == f"file://{repo}"
    finally:
        for b in bundles:
            b.close()


def test_git_clone_records_the_resolved_commit(tmp_path, monkeypatch):
    """A record has to say which revision it carries. `ref` is what was asked for
    and may be a branch; `commit` is what was actually cloned. Read inside
    _git_clone because .git is deleted right after."""
    _allow_file_scheme(monkeypatch)
    repo = tmp_path / "repo"
    _make_repo(repo, {"SKILL.md": _md("committed")})
    head = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout.strip()

    bundles = si.bundles_from_git(f"file://{repo}")
    try:
        assert bundles[0].source.commit == head
        assert len(bundles[0].source.commit) == 40
    finally:
        bundles[0].close()


def test_git_clone_commit_differs_between_revisions(tmp_path, monkeypatch):
    """Re-importing after an upstream change has to surface a different commit —
    that is the whole point of recording it."""
    _allow_file_scheme(monkeypatch)
    repo = tmp_path / "repo"
    _make_repo(repo, {"SKILL.md": _md("moving", version="1.0.0")})
    first = si.bundles_from_git(f"file://{repo}")
    try:
        commit_one = first[0].source.commit
    finally:
        first[0].close()

    (repo / "SKILL.md").write_text(_md("moving", version="2.0.0"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bump")

    second = si.bundles_from_git(f"file://{repo}")
    try:
        assert second[0].source.commit != commit_one
        assert second[0].version == "2.0.0"
    finally:
        second[0].close()


def test_a_source_dict_without_a_commit_still_loads(tmp_path, monkeypatch):
    """A record whose source names no commit loads."""
    legacy = {"kind": "git", "url": "https://github.com/o/r", "ref": "main"}
    source = si.SkillSource(**legacy)
    assert source.commit is None


def test_git_clone_ref_checkout(tmp_path, monkeypatch):
    _allow_file_scheme(monkeypatch)
    repo = tmp_path / "repo"
    _make_repo(repo, {"SKILL.md": _md("root-skill", version="1.0.0")})
    _git(repo, "tag", "v1")
    (repo / "SKILL.md").write_text(_md("root-skill", version="2.0.0"))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "v2")

    bundles = si.bundles_from_git(f"file://{repo}", ref="v1")
    try:
        assert bundles[0].version == "1.0.0"  # the tagged revision, not HEAD
        assert bundles[0].source.ref == "v1"
        assert bundles[0].source.subdir is None  # skill at repo root
    finally:
        bundles[0].close()


def test_git_clone_subdir_selection(tmp_path, monkeypatch):
    _allow_file_scheme(monkeypatch)
    repo = tmp_path / "repo"
    _make_repo(repo, {
        "skills/alpha/SKILL.md": _md("alpha"),
        "skills/beta/SKILL.md": _md("beta"),
    })
    bundles = si.bundles_from_git(f"file://{repo}", subdir="skills/alpha")
    try:
        assert [b.name for b in bundles] == ["alpha"]
    finally:
        bundles[0].close()


def test_git_subdir_traversal_rejected(tmp_path, monkeypatch):
    _allow_file_scheme(monkeypatch)
    repo = tmp_path / "repo"
    _make_repo(repo, {"SKILL.md": _md("root-skill")})
    with pytest.raises(si.SkillValidationError, match="subdir"):
        si.bundles_from_git(f"file://{repo}", subdir="../../etc")


def test_git_zero_skills_error(tmp_path, monkeypatch):
    _allow_file_scheme(monkeypatch)
    repo = tmp_path / "repo"
    _make_repo(repo, {"README.md": "no skills here\n"})
    with pytest.raises(si.SkillValidationError, match="no SKILL.md"):
        si.bundles_from_git(f"file://{repo}")


def test_git_rejects_non_https():
    # default guard: only https:// is accepted
    for bad in ("http://github.com/o/r", "git://github.com/o/r", "file:///tmp/x", "ssh://x/y"):
        with pytest.raises(si.SkillValidationError, match="https"):
            si.bundles_from_git(bad)


def test_git_rejects_non_public_host():
    # SSRF parity with the url acquirer: cloud-metadata / loopback hosts refused
    for bad in ("https://169.254.169.254/repo.git", "https://127.0.0.1/o/r"):
        with pytest.raises(si.SkillValidationError):
            si.bundles_from_git(bad)


# ---------- token redaction ----------

def test_git_clone_redacts_token_on_failure(tmp_path, monkeypatch):
    token = "supersecrettoken123"

    def fake_run(cmd, **kwargs):
        assert any(token in str(c) for c in cmd)  # token IS injected into clone URL
        return types.SimpleNamespace(
            returncode=1,
            stderr=f"fatal: unable to access 'https://x-access-token:{token}@github.com/o/r/'",
            stdout="",
        )

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    with pytest.raises(si.SkillValidationError) as exc:
        si._git_clone("https://github.com/o/r", None, token, tmp_path)
    message = str(exc.value)
    assert "***" in message
    assert token not in message


def test_git_clone_redacts_url_embedded_creds(tmp_path, monkeypatch):
    # creds pasted into the URL field (not the token param) must not leak either
    def fake_run(cmd, **kwargs):
        return types.SimpleNamespace(
            returncode=1,
            stderr="fatal: unable to access 'https://alice:hunter2@github.com/o/r/'",
            stdout="",
        )

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    with pytest.raises(si.SkillValidationError) as exc:
        si._git_clone("https://alice:hunter2@github.com/o/r", None, None, tmp_path)
    message = str(exc.value)
    assert "hunter2" not in message
    assert "alice" not in message
    assert "***@github.com" in message


# ---------- archive fallback (git missing) ----------

def test_git_missing_archive_fallback_known_host(monkeypatch):
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    zip_bytes = _archive_zip(
        {"SKILL.md": _md("archived"), "scripts/x.py": "x\n"}, wrapper="repo-main"
    )
    captured: dict = {}

    def fake_download(url, headers, max_bytes=si.SKILL_BUNDLE_MAX_BYTES):
        captured["url"] = url
        captured["headers"] = headers
        return zip_bytes

    monkeypatch.setattr(si, "_download_archive", fake_download)
    # The archive path can only be immutable when the caller names a commit, so a
    # SHA ref is required here (a branch archive can move under the record).
    bundles = si.bundles_from_git(
        "https://github.com/org/repo", ref="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", token="tkn"
    )
    try:
        assert bundles[0].name == "archived"
        assert bundles[0].files == ["SKILL.md", "scripts/x.py"]  # wrapper dir stripped
        assert bundles[0].source.kind == "git"
        assert bundles[0].source.commit == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        assert captured["url"] == "https://github.com/org/repo/archive/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.zip"
        assert captured["headers"]["Authorization"] == "Bearer tkn"
    finally:
        bundles[0].close()


def test_git_missing_archive_fallback_gitlab_ref(monkeypatch):
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    captured: dict = {}

    def fake_download(url, headers, max_bytes=si.SKILL_BUNDLE_MAX_BYTES):
        captured["url"] = url
        return _archive_zip({"SKILL.md": _md("x-skill")}, wrapper="repo-v1")

    monkeypatch.setattr(si, "_download_archive", fake_download)
    bundles = si.bundles_from_git(
        "https://gitlab.com/org/repo", ref="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    )
    try:
        assert bundles[0].name == "x-skill"
        assert captured["url"] == (
            "https://gitlab.com/org/repo/-/archive/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/repo-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.zip"
        )
    finally:
        bundles[0].close()


def test_git_missing_archive_requires_a_commit_ref(monkeypatch):
    """A skill becomes deployable code, so its source must be immutable. The
    archive endpoint can only serve a named ref, so without the git CLI the caller
    has to supply a commit SHA — and is told both ways forward."""
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))

    def boom(url, headers, max_bytes=si.SKILL_BUNDLE_MAX_BYTES):  # pragma: no cover
        raise AssertionError("must not download before the commit check")

    monkeypatch.setattr(si, "_download_archive", boom)
    with pytest.raises(si.SkillValidationError) as exc:
        si.bundles_from_git("https://gitlab.com/org/repo")
    assert "immutable commit" in exc.value.message
    assert "git-install" in exc.value.message
    assert "40-character" in exc.value.message


def test_git_missing_archive_refuses_a_branch_ref(monkeypatch):
    """A branch moves, so it cannot pin what a deployed agent carries."""
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    with pytest.raises(si.SkillValidationError, match="immutable commit"):
        si.bundles_from_git("https://github.com/org/repo", ref="main")


def test_git_missing_archive_fallback_large_repo(monkeypatch):
    """The archive is a WHOLE repo, so the per-skill 200-file cap must not
    apply at extraction — a >200-file monorepo with one small skill in the
    requested subdir imports fine."""
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    files = {f"src/mod{i}/file{i}.py": "x\n" for i in range(250)}
    files["skills/tiny/SKILL.md"] = _md("tiny")
    zip_bytes = _archive_zip(files, wrapper="repo-main")
    monkeypatch.setattr(
        si, "_download_archive",
        lambda url, headers, max_bytes=si.SKILL_BUNDLE_MAX_BYTES: zip_bytes,
    )
    bundles = si.bundles_from_git(
        "https://github.com/org/repo",
        ref="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        subdir="skills/tiny",
    )
    try:
        assert len(bundles) == 1
        assert bundles[0].name == "tiny"
        assert bundles[0].files == ["SKILL.md"]
    finally:
        bundles[0].close()


def test_git_missing_unknown_host_raises(monkeypatch):
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    with pytest.raises(si.GitUnavailableError) as exc:
        si.bundles_from_git("https://git.example.com/org/repo")
    assert exc.value.status_code == 503
    assert exc.value.code == "registry.git_unavailable"
    assert exc.value.detail["host"] == "git.example.com"
    assert "install" in exc.value.detail
    assert "hint" in exc.value.detail["install"]


# ---------- capabilities + install helpers ----------

def test_capabilities_reports_git_missing(monkeypatch):
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    caps = si.git_capabilities()
    assert caps["available"] is False
    assert caps["version"] is None
    assert "github.com" in caps["fallback_hosts"]
    assert set(caps["install"]) == {"auto_installable", "package_manager", "hint"}


def test_install_git_not_auto_installable_does_not_execute(monkeypatch):
    monkeypatch.setattr(si, "_detect_package_manager", lambda: (None, None))

    def fail_if_called(*a, **k):
        raise AssertionError("subprocess.run must not run when not auto-installable")

    monkeypatch.setattr(si.subprocess, "run", fail_if_called)
    res = si.install_git()
    assert res["ok"] is False
    assert res["package_manager"] is None
    assert "hint" in res


def test_install_git_success_path(monkeypatch):
    monkeypatch.setattr(
        si, "_detect_package_manager",
        lambda: ("apt-get", ["apt-get", "install", "-y", "git"]),
    )
    monkeypatch.setattr(si, "_has_root_or_sudo", lambda: True)
    monkeypatch.setattr(si.os, "geteuid", lambda: 0)  # root → no sudo prefix
    calls: dict = {}

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        return types.SimpleNamespace(returncode=0, stdout="installed", stderr="")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, "2.44.0"))
    res = si.install_git()
    assert res == {"ok": True, "git_version": "2.44.0"}
    assert calls["cmd"] == ["apt-get", "install", "-y", "git"]


# ---------- a clone that does not finish in time ----------

def _never_finishes(cmd, **kwargs):
    raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])


def test_a_clone_that_times_out_says_to_upload_a_zip_instead(tmp_path, monkeypatch):
    """From the China regions a public git host answers slowly: a repository of more than
    about 100 KB does not arrive in the 60 seconds a clone gets. The limit stays; the
    answer names its own code and says what works instead."""
    token = "supersecrettoken123"
    monkeypatch.setattr(si.subprocess, "run", _never_finishes)
    with pytest.raises(si.GitCloneTimeoutError) as exc:
        si._git_clone("https://github.com/o/r", None, token, tmp_path)
    error = exc.value
    assert (error.code, error.status_code) == ("registry.git_clone_timeout", 422)
    assert error.detail == {"timeout_seconds": 60}
    assert "timed out after 60s" in error.message and "as a zip instead" in error.message
    assert token not in error.message and "github.com" not in error.message
    # still the refusal of a bundle for the callers that report one skill at a time
    assert isinstance(error, si.SkillValidationError)
    assert si._GIT_CLONE_TIMEOUT_S == 60


# ---------- a clone that will plainly not arrive is not waited on ----------
#
# A host that accepts no connection, or delivers a trickle, is given up after a few
# seconds with the answer the 60-second limit gives.

def _public_host(monkeypatch):
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, "2.43.0"))
    for name in si._PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def test_a_host_that_accepts_no_connection_is_given_up_before_git_starts(monkeypatch):
    _public_host(monkeypatch)
    asked: list[tuple[str, int]] = []
    monkeypatch.setattr(
        si, "_connects", lambda address, port: asked.append((address, port)) or False)
    started: list[list[str]] = []
    monkeypatch.setattr(si.subprocess, "run", lambda cmd, **_k: started.append(cmd))
    with pytest.raises(si.GitCloneTimeoutError) as exc:
        si.bundles_from_git("https://github.com:8443/o/r", token="supersecrettoken123")
    error = exc.value
    assert (error.code, error.status_code) == ("registry.git_clone_timeout", 422)
    assert error.detail == {"connect_timeout_seconds": 5}
    assert "nothing answered" in error.message and "as a zip instead" in error.message
    assert "supersecrettoken123" not in error.message and "github.com" not in error.message
    # asked at the address that was judged, on the port of the address; git never ran
    assert asked == [(".".join(["140", "82", "112", "3"]), 8443)]
    assert started == []


def test_the_probe_is_a_connection_and_takes_a_few_seconds_at_most(monkeypatch):
    import socket
    import time

    monkeypatch.setattr(si, "_connects", _REAL_CONNECTS)
    for name in si._PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    assert si._GIT_CONNECT_TIMEOUT_S <= 5
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        assert si._host_answers(["127.0.0.1"], port) is True
    finally:
        listener.close()
    began = time.monotonic()
    assert si._host_answers(["127.0.0.1"], port) is False  # nothing listens there now
    assert time.monotonic() - began < si._GIT_CONNECT_TIMEOUT_S + 1
    # one address that answers is enough, whichever it is
    monkeypatch.setattr(si, "_connects", lambda address, _port: address == "b")
    assert si._host_answers(["a", "b", "c"], 443) is True


def test_the_probe_is_not_asked_where_git_goes_through_a_proxy(monkeypatch):
    """With a proxy in the environment it is the proxy that connects to the host."""
    _public_host(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:3128")
    monkeypatch.setattr(si, "_connects", lambda address, port: pytest.fail("probed"))
    started: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        started.append(cmd)
        return types.SimpleNamespace(returncode=128, stdout="", stderr="fatal: not found")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    with pytest.raises(si.SkillValidationError, match="git clone failed"):
        si.bundles_from_git("https://github.com/o/r")
    assert started


def test_git_is_told_to_end_a_transfer_that_trickles(tmp_path, monkeypatch):
    started: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        started.append(cmd)
        return types.SimpleNamespace(returncode=128, stdout="", stderr="fatal: not found")

    monkeypatch.setattr(si.subprocess, "run", fake_run)
    with pytest.raises(si.SkillValidationError):
        si._git_clone("https://github.com/o/r", None, None, tmp_path)
    cmd = started[0]
    options = cmd[: cmd.index("clone")]
    assert "http.lowSpeedLimit=100000" in options and "http.lowSpeedTime=8" in options
    assert si._GIT_SLOW_SECONDS < 10 < si._GIT_CLONE_TIMEOUT_S


def test_a_transfer_git_ended_as_too_slow_says_to_upload_a_zip_instead(tmp_path, monkeypatch):
    token = "supersecrettoken123"

    def too_slow(cmd, **_kwargs):
        return types.SimpleNamespace(
            returncode=128, stdout="",
            stderr=f"Cloning into 'x'...\nfatal: unable to access "
                   f"'https://x-access-token:{token}@github.com/o/r/': Operation too slow. "
                   "Less than 100000 bytes/sec transferred the last 8 seconds")

    monkeypatch.setattr(si.subprocess, "run", too_slow)
    with pytest.raises(si.GitCloneTimeoutError) as exc:
        si._git_clone("https://github.com/o/r", None, token, tmp_path)
    error = exc.value
    assert (error.code, error.status_code) == ("registry.git_clone_timeout", 422)
    assert error.detail == {"slow_seconds": 8, "min_bytes_per_second": 100000}
    assert "less than 100 kB/s for 8s" in error.message and "as a zip instead" in error.message
    assert token not in error.message and "github.com" not in error.message


@pytest.mark.skipif(shutil.which("git") is None, reason="needs the git binary")
def test_a_real_git_gives_up_on_a_host_that_trickles(tmp_path, monkeypatch):
    """The answer depends on git's own words for the transfer it ended: a real git against
    a server that sends a few bytes a second, with the window shortened for the test."""
    import http.server
    import threading
    import time

    class Trickle(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/x-git-upload-pack-advertisement")
            self.send_header("Content-Length", "10000000")
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b"0" * 100)
                    self.wfile.flush()
                    time.sleep(0.5)
            except OSError:
                pass

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Trickle)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(si, "_ALLOWED_GIT_SCHEMES", ("https://", "http://"))
    monkeypatch.setattr(si, "_GIT_SLOW_SECONDS", 2)
    began = time.monotonic()
    try:
        with pytest.raises(si.GitCloneTimeoutError) as exc:
            si._git_clone(f"http://127.0.0.1:{server.server_address[1]}/o/r.git", None, None,
                          tmp_path / "dst")
    finally:
        server.shutdown()
    assert exc.value.detail == {"slow_seconds": 2, "min_bytes_per_second": 100000}
    assert time.monotonic() - began < 20


def test_the_inspect_route_answers_an_unreachable_host_at_once(client, monkeypatch):
    _public_host(monkeypatch)
    monkeypatch.setattr(si, "_connects", lambda address, port: False)
    monkeypatch.setattr(si.subprocess, "run", lambda cmd, **_k: pytest.fail("git was started"))
    res = client.post("/api/registry/skills/inspect",
                      json={"source": {"kind": "git", "url": "https://github.com/o/r"}})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "registry.git_clone_timeout"
    assert body["detail"] == {"connect_timeout_seconds": 5}
    assert "import the skill as a zip instead" in body["message"]


def test_the_inspect_route_answers_a_clone_timeout_with_its_own_code(client, monkeypatch):
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, "2.43.0"))
    monkeypatch.setattr(si.subprocess, "run", _never_finishes)
    res = client.post("/api/registry/skills/inspect",
                      json={"source": {"kind": "git", "url": "https://github.com/o/r"}})
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == "registry.git_clone_timeout"
    assert body["detail"] == {"timeout_seconds": 60}
    assert "import the skill as a zip instead" in body["message"]
