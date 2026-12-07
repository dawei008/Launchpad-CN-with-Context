"""A git skill import never follows a symbolic link.

The repository is one a member names, so a link in it is a path the MEMBER chose and the
BACKEND would read: `evil/SKILL.md -> /proc/self/environ` would make the inspect answer
quote the backend's own environment (the built-in administrator's password is in it), and
`good/notes.txt -> <a host file>` would put that file into the skill's bundle in S3. The zip
upload and the "from a URL" source refuse links; these tests hold the git source to the
same rule, with a real `git` and a local repository (no network).

Three layers, each tested alone further down:

1. `git -c core.symlinks=false clone` — git itself never creates a link on disk;
2. the cloned commit's tree is listed and an import whose repository holds a link
   (file or directory, wherever it points) is refused as a whole, with the paths named;
3. the staged tree is walked without following anything, and every read / upload of a
   bundle file goes through a check that the file is a regular one inside the bundle.

No assertion here prints what a link points at: a leak is reduced to a boolean first, so a
red run does not put the test process's environment into a log.
"""

import io
import os
import subprocess
import tempfile
import types
import zipfile
from pathlib import Path

import pytest

import app.routers.registry as registry_router
import app.services.registry_console as console_mod
from app.core.db import DEFAULT_WORKSPACE_ID
from app.services import aws_clients
from app.services import registry_backend as reg
from app.services import skill_ingest as si
from app.services.principal import LOCAL_OPERATOR
from app.services.registry_local import LocalRegistryBackend
from tests.conftest import set_default_resources, ws_ctx
from tests.skill_records import unversioned

ENVIRON = "/proc/self/environ"
needs_proc = pytest.mark.skipif(
    not os.path.exists(ENVIRON), reason="no /proc/self/environ on this platform"
)

SECRET = "HOST-ONLY-" + "c0ffee" * 6  # what the host file holds; never in a repository


def _md(name: str) -> str:
    return f"---\nname: {name}\ndescription: d\nversion: 0.1.0\n---\n# {name}\n"


def _git(cwd, *args) -> None:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(
        ["git", "-c", "core.symlinks=true", *args],
        cwd=cwd, check=True, capture_output=True, text=True, env=env,
    )


def _make_repo(path: Path, files: dict[str, str], links: dict[str, str]) -> str:
    """A local repository whose commit holds ``files`` and the symbolic ``links``
    (path → target, committed as links: mode 120000). Returns its file:// address."""
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-q")
    for rel, content in files.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    for rel, target in links.items():
        p = path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, p)
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "init")
    modes = subprocess.run(
        ["git", "-C", str(path), "ls-tree", "-r", "HEAD"],
        capture_output=True, text=True, check=True,
    ).stdout
    assert modes.count("120000 ") == len(links)  # the fixture really committed links
    return f"file://{path}"


def _environ_head() -> str:
    """The start of this process's environment, as the backend would have quoted it."""
    raw = Path(ENVIRON).read_bytes()[:400]
    return raw.decode("utf-8", errors="replace")


def _quotes_environ(text: str) -> bool:
    head = _environ_head()
    # a JSON answer escapes the NUL separators, so compare entry by entry
    entries = [e for e in head.split("\x00") if len(e) > 12][:3]
    return bool(entries) and any(e in text for e in entries)


@pytest.fixture
def host_file(tmp_path) -> Path:
    """A file of the HOST's (outside every repository), standing for the session
    signing key or the ledger."""
    path = tmp_path / "host" / "session_secret"
    path.parent.mkdir()
    path.write_text(SECRET)
    return path


@pytest.fixture
def stage(tmp_path, monkeypatch) -> Path:
    """Where the import stages its clones, so a test can see that nothing is left."""
    path = tmp_path / "stage"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


@pytest.fixture(autouse=True)
def local_repositories(monkeypatch):
    monkeypatch.setattr(si, "_ALLOWED_GIT_SCHEMES", ("https://", "file://"))
    registry_router._staging.clear()
    yield
    for entry in registry_router._staging.values():
        for bundle in entry["bundles"]:
            bundle.close()
    registry_router._staging.clear()


class RecordingS3:
    """Keeps what an upload would have sent, so a test can ask whether a host file's
    content left the machine."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def upload_file(self, src, bucket, key):
        self.objects[key] = Path(src).read_bytes()

    def delete_object(self, Bucket, Key):  # noqa: N803 (boto3 kwarg names)
        self.objects.pop(Key, None)

    def delete_objects(self, Bucket, Delete, **kw):  # noqa: N803 — boto kwargs
        for obj in Delete.get("Objects", []):
            self.objects.pop(obj["Key"], None)
        return {"Deleted": [{"Key": o["Key"]} for o in Delete.get("Objects", [])]}

    def get_paginator(self, op):
        assert op == "list_objects_v2"
        live = list(self.objects)

        class _Pages:
            def paginate(self, Bucket, Prefix):  # noqa: N803
                yield {"Contents": [{"Key": k} for k in live if k.startswith(Prefix)]}

        return _Pages()

    def carried(self, secret: str) -> bool:
        return any(secret.encode() in body for body in self.objects.values())


def _aws(monkeypatch) -> RecordingS3:
    s3 = RecordingS3()
    set_default_resources({"artifacts_bucket": "bkt"})
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: s3)
    reg.set_backend(LocalRegistryBackend())
    return s3


def _refused(url: str, **kwargs) -> si.SkillValidationError:
    with pytest.raises(si.SkillValidationError) as caught:
        bundles = si.bundles_from_git(url, **kwargs)
        for b in bundles:  # only reached while the import is not refused
            b.close()
    return caught.value


# ---------- the two cases above, real git, function level ----------

@needs_proc
def test_a_skill_md_linked_to_the_process_environment_is_refused(tmp_path, stage):
    url = _make_repo(tmp_path / "repo", {}, {"evil/SKILL.md": ENVIRON})
    exc = _refused(url)
    assert "symbolic link" in exc.message
    assert "evil/SKILL.md" in exc.message
    assert not _quotes_environ(exc.message + repr(exc.detail))
    assert list(stage.iterdir()) == []  # the clone is not kept


def test_a_bundle_file_linked_to_a_host_file_is_refused(tmp_path, stage, host_file):
    url = _make_repo(
        tmp_path / "repo",
        {"good/SKILL.md": _md("good")},
        {"good/notes.txt": str(host_file)},
    )
    exc = _refused(url)
    assert "symbolic link" in exc.message
    assert "good/notes.txt" in exc.message
    assert SECRET not in exc.message + repr(exc.detail)
    assert list(stage.iterdir()) == []


@pytest.mark.parametrize(
    ("link", "target"),
    [
        ("good/docs", "../shared"),          # a directory, inside the repository
        ("good/copy.md", "SKILL.md"),        # a file, inside the repository
        ("good/etc", "/etc"),                # a directory of the host
        ("good/gone", "nowhere/at/all"),     # dangling
        ("latest", "good"),                  # outside every skill directory
        ("shared/up", "../.."),              # out of the repository, by `..`
    ],
)
def test_every_kind_of_link_refuses_the_whole_import(tmp_path, stage, link, target):
    """No link is a safe one: where it points is the member's to change with the next
    commit, and a reimport reads the repository again."""
    url = _make_repo(
        tmp_path / "repo",
        {"good/SKILL.md": _md("good"), "shared/ref.md": "# shared\n"},
        {link: target},
    )
    exc = _refused(url)
    assert "symbolic link" in exc.message
    assert link in exc.message
    assert list(stage.iterdir()) == []


def test_a_link_outside_the_chosen_subdir_still_refuses(tmp_path, stage, host_file):
    url = _make_repo(
        tmp_path / "repo",
        {"skills/a/SKILL.md": _md("alpha")},
        {"elsewhere/key": str(host_file)},
    )
    exc = _refused(url, subdir="skills/a")
    assert "elsewhere/key" in exc.message


def test_the_refusal_names_a_few_links_and_counts_the_rest(tmp_path, stage):
    links = {f"good/l{i:02d}": "SKILL.md" for i in range(12)}
    url = _make_repo(tmp_path / "repo", {"good/SKILL.md": _md("good")}, links)
    exc = _refused(url)
    assert "12 symbolic links" in exc.message
    assert "good/l00" in exc.message and "good/l11" not in exc.message
    assert sorted(exc.detail["symlinks"]) == sorted(links)  # the full list, for a caller


def test_a_repository_without_links_still_imports(tmp_path, stage):
    url = _make_repo(
        tmp_path / "repo",
        {"good/SKILL.md": _md("good"), "good/scripts/run.py": "print(1)\n"}, {},
    )
    bundles = si.bundles_from_git(url)
    try:
        assert [b.name for b in bundles] == ["good"]
        assert bundles[0].files == ["SKILL.md", "scripts/run.py"]
    finally:
        for b in bundles:
            b.close()


def test_a_reimport_of_a_source_that_gained_a_link_is_refused(tmp_path, stage, host_file):
    """The record's source is read again at every reimport — a repository that was
    clean when it was imported does not stay clean."""
    repo = tmp_path / "repo"
    url = _make_repo(repo, {"SKILL.md": _md("moving")}, {})
    si.bundle_from_source({"kind": "git", "url": url}).close()

    os.symlink(str(host_file), repo / "notes.txt")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "link")
    with pytest.raises(si.SkillValidationError, match="symbolic link"):
        si.bundle_from_source({"kind": "git", "url": url}).close()


def test_the_detail_clips_a_long_path(tmp_path, stage):
    """What a repository names is echoed back; 200 paths of any length would be an
    answer of the member's choosing in size."""
    long = "good/" + "n" * 200
    url = _make_repo(tmp_path / "repo", {"good/SKILL.md": _md("good")}, {long: "SKILL.md"})
    exc = _refused(url)
    assert exc.detail["count"] == 1
    assert all(len(path) <= 120 for path in exc.detail["symlinks"])
    assert long not in exc.message


def test_a_file_name_that_is_not_utf8_is_refused_not_a_server_error(tmp_path, stage):
    repo = tmp_path / "repo"
    _make_repo(repo, {"SKILL.md": _md("odd")}, {})
    with open(os.fsencode(str(repo)) + b"/bad\xff.md", "wb") as handle:
        handle.write(b"x")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "odd name")
    exc = _refused(f"file://{repo}")
    assert "not valid UTF-8" in exc.message
    exc.message.encode("utf-8")  # the refusal itself can be sent
    assert list(stage.iterdir()) == []


def test_a_tree_that_cannot_be_walked_is_refused_not_a_server_error(tmp_path, monkeypatch):
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "SKILL.md").write_text(_md("deep"))

    def too_long(path):
        raise OSError(36, "File name too long")

    monkeypatch.setattr(si.os, "scandir", too_long)
    with pytest.raises(si.SkillValidationError, match="cannot be read"):
        si._bundle_from_dir(root, si.SkillSource(kind="git"), None)


def test_an_empty_repository_is_still_told_it_has_no_skill(tmp_path, stage):
    """No commit, so no tree to list and nothing on disk: the answer is the scan's."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    exc = _refused(f"file://{repo}")
    assert "no SKILL.md found" in exc.message
    assert list(stage.iterdir()) == []


# ---------- the same through the routes ----------

def _inspect(client, url: str):
    return client.post(
        "/api/registry/skills/inspect", json={"source": {"kind": "git", "url": url}}
    )


def _import_whatever_was_staged(client, inspected, route: str) -> None:
    """Were the inspect to answer 200, the import would go on to upload; walk it
    so the test fails on what actually left the machine. Nothing to do once refused."""
    if inspected.status_code != 200:
        return
    body = inspected.json()
    client.post(route, json={
        "staging_id": body["staging_id"],
        "selections": [{"index": s["index"]} for s in body["skills"]],
    })


@needs_proc
def test_inspect_never_answers_with_the_backend_environment(client, tmp_path, stage):
    url = _make_repo(tmp_path / "repo", {}, {"evil/SKILL.md": ENVIRON})
    res = _inspect(client, url)
    leaked = _quotes_environ(res.text)
    assert not leaked
    assert res.status_code == 422
    body = res.json()
    assert body["code"] == "registry.skill_invalid"
    assert "symbolic link" in body["message"] and "evil/SKILL.md" in body["message"]
    assert registry_router._staging == {}  # nothing parked for a later import
    assert list(stage.iterdir()) == []


@pytest.mark.parametrize(
    "route", ["/api/registry/skills/import", "/api/agent-skills/import"]
)
def test_import_never_uploads_a_host_file(
    client, monkeypatch, tmp_path, stage, host_file, route
):
    s3 = _aws(monkeypatch)
    url = _make_repo(
        tmp_path / "repo",
        {"good/SKILL.md": _md("good")},
        {"good/notes.txt": str(host_file)},
    )
    res = _inspect(client, url)
    _import_whatever_was_staged(client, res, route)

    assert not s3.carried(SECRET)
    assert s3.objects == {}
    assert res.status_code == 422
    assert "good/notes.txt" in res.json()["message"]
    assert registry_router._staging == {}
    assert list(stage.iterdir()) == []


def test_reimport_route_refuses_a_source_that_gained_a_link(
    client, monkeypatch, tmp_path, stage, host_file
):
    """The record stays as it was: its files in S3 are not swept for a refused source."""
    s3 = _aws(monkeypatch)
    repo = tmp_path / "repo"
    url = _make_repo(repo, {"SKILL.md": _md("moving"), "notes.txt": "plain\n"}, {})
    inspected = _inspect(client, url)
    assert inspected.status_code == 200
    imported = client.post("/api/registry/skills/import", json={
        "staging_id": inspected.json()["staging_id"], "selections": [{"index": 0}],
    })
    (item,) = imported.json()["records"]
    assert item["ok"] is True
    before = dict(s3.objects)
    assert sorted(unversioned(before)) == ["skills/moving/SKILL.md", "skills/moving/notes.txt"]

    (repo / "notes.txt").unlink()
    os.symlink(str(host_file), repo / "notes.txt")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "link")
    res = client.post(f"/api/registry/records/{item['record']['record_id']}/reimport")

    assert not s3.carried(SECRET)
    assert res.status_code == 422
    body = res.json()
    assert body["code"] == "registry.skill_invalid"
    assert body["detail"] == {"symlinks": ["notes.txt"], "count": 1}
    assert s3.objects == before
    assert list(stage.iterdir()) == []


def test_the_reimport_upload_refuses_a_link_on_its_own(monkeypatch, host_file):
    """Validation lost: the upload of a re-acquired bundle still hands S3 nothing that
    is reached through a link."""
    s3 = _aws(monkeypatch)
    workspace = ws_ctx({"artifacts_bucket": "bkt"})
    first = _clean_bundle()
    try:
        record = console_mod.register_skill_bundle(first, workspace)
    finally:
        first.close()
    bundle = _clean_bundle()
    _plant(bundle, "notes.txt", host_file)
    monkeypatch.setattr(console_mod, "validate_bundle", lambda bundle: None)
    try:
        with pytest.raises(si.SkillValidationError, match="symbolic link"):
            console_mod._reupload_and_update(
                reg.get_backend(), record, "planted", bundle, workspace
            )
    finally:
        bundle.close()
    assert not s3.carried(SECRET)


# ---------- each layer alone ----------

def _without_the_tree_check(monkeypatch) -> None:
    monkeypatch.setattr(si, "_git_tree_symlinks", lambda *a, **k: [])


def _git_that_checks_links_out(monkeypatch) -> list[list[str]]:
    """Run git as if the `core.symlinks=false` setting were lost: links land on disk as
    links. Returns the clone command lines seen (with the setting still in them)."""
    real_run = subprocess.run
    seen: list[list[str]] = []

    def run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "clone" in cmd:
            seen.append(list(cmd))
            at = cmd.index("core.symlinks=false")
            cmd = cmd[: at - 1] + cmd[at + 1:]  # the value and the `-c` before it
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(si.subprocess, "run", run)
    return seen


@needs_proc
def test_layer_1_git_is_told_not_to_create_links(tmp_path, stage, monkeypatch, host_file):
    """With the tree check off, what git leaves on disk is a small regular file holding the
    link's target as text — nothing of the host is read through it."""
    _without_the_tree_check(monkeypatch)
    url = _make_repo(
        tmp_path / "repo",
        {"good/SKILL.md": _md("good")},
        {"good/notes.txt": str(host_file), "evil/SKILL.md": ENVIRON},
    )
    bundles = si.bundles_from_git(url)
    try:
        for b in bundles:
            for rel in b.files:
                assert not (b.root / rel).is_symlink()
        good = next(b for b in bundles if b.source.subdir == "good")
        assert (good.root / "notes.txt").read_text() == str(host_file)
        evil = next(b for b in bundles if b.source.subdir == "evil")
        assert evil.skill_md == ENVIRON  # the path as text, not the file behind it
    finally:
        for b in bundles:
            b.close()


def test_layer_1_the_setting_is_on_the_clone_command(tmp_path, stage, monkeypatch):
    seen = _git_that_checks_links_out(monkeypatch)
    url = _make_repo(tmp_path / "repo", {"SKILL.md": _md("plain")}, {})
    for b in si.bundles_from_git(url):
        b.close()
    (cmd,) = seen
    at = cmd.index("core.symlinks=false")
    assert cmd[at - 1] == "-c" and at < cmd.index("clone")  # a git option, not clone's


def test_layer_2_the_tree_check_alone_refuses(tmp_path, stage, monkeypatch, host_file):
    """Links checked out as links (the setting lost) — the listing of the commit's tree
    still refuses before anything of the working tree is read."""
    _git_that_checks_links_out(monkeypatch)
    read: list[str] = []
    monkeypatch.setattr(
        si, "_scan_git_bundles", lambda *a, **k: read.append("scanned") or []
    )
    url = _make_repo(
        tmp_path / "repo",
        {"good/SKILL.md": _md("good")},
        {"good/notes.txt": str(host_file)},
    )
    exc = _refused(url)
    assert "good/notes.txt" in exc.message
    assert read == []


def test_layer_2_an_unreadable_tree_is_refused(tmp_path, stage, monkeypatch):
    """The check fails closed: a tree that cannot be listed is not imported."""
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "ls-tree" in cmd and "-z" in cmd:  # the product's
            return subprocess.CompletedProcess(cmd, 128, "", "fatal: not a tree")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(si.subprocess, "run", run)
    url = _make_repo(tmp_path / "repo", {"SKILL.md": _md("plain")}, {})
    exc = _refused(url)
    assert "symbolic link" in exc.message
    assert list(stage.iterdir()) == []


@pytest.mark.parametrize("failure", ["timeout", "no git", "malformed listing"])
def test_layer_2_a_listing_that_fails_any_other_way_is_refused(
    tmp_path, stage, monkeypatch, failure
):
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "ls-tree" in cmd and "-z" in cmd:  # the product's
            if failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, 1)
            if failure == "no git":
                raise FileNotFoundError("git")
            return subprocess.CompletedProcess(cmd, 0, b"100644 blob abc SKILL.md\0", b"")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(si.subprocess, "run", run)
    url = _make_repo(tmp_path / "repo", {"SKILL.md": _md("plain")}, {})
    exc = _refused(url)
    assert "could not check the repository for symbolic links" in exc.message
    assert list(stage.iterdir()) == []


@pytest.mark.parametrize(
    ("link", "target"),
    [
        ("good/notes.txt", "{host}"),
        ("good/docs", "../shared"),
        ("latest", "good"),
    ],
)
def test_layer_3_the_staged_tree_is_walked_without_following(
    tmp_path, stage, monkeypatch, host_file, link, target
):
    """Both git layers lost: the links are on disk, and the scan of the staged tree
    refuses the import."""
    _git_that_checks_links_out(monkeypatch)
    _without_the_tree_check(monkeypatch)
    url = _make_repo(
        tmp_path / "repo",
        {"good/SKILL.md": _md("good"), "shared/ref.md": "# shared\n"},
        {link: target.format(host=host_file)},
    )
    exc = _refused(url)
    assert "symbolic link" in exc.message
    assert link in exc.message
    assert list(stage.iterdir()) == []


@needs_proc
def test_layer_3_a_linked_skill_md_is_not_read(tmp_path, stage, monkeypatch):
    _git_that_checks_links_out(monkeypatch)
    _without_the_tree_check(monkeypatch)
    url = _make_repo(tmp_path / "repo", {}, {"evil/SKILL.md": ENVIRON})
    exc = _refused(url)
    assert "evil/SKILL.md" in exc.message
    assert not _quotes_environ(exc.message + repr(exc.detail))


def _clean_bundle() -> si.SkillBundle:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SKILL.md", _md("planted"))
        zf.writestr("scripts/run.py", "print(1)\n")
    return si.bundle_from_zip(buf.getvalue())


def _plant(bundle: si.SkillBundle, rel: str, target: Path) -> None:
    """Put a link into an already staged bundle and list it as one of its files — the
    state every acquire-side check would have had to miss."""
    os.symlink(str(target), bundle.root / rel)
    bundle.files = sorted([*bundle.files, rel])


def test_a_bundle_directory_with_a_link_is_not_described(tmp_path, host_file):
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "SKILL.md").write_text(_md("direct"))
    os.symlink(str(host_file), root / "notes.txt")
    with pytest.raises(si.SkillValidationError, match="symbolic link"):
        si._bundle_from_dir(root, si.SkillSource(kind="git"), None)


@needs_proc
def test_a_skill_md_that_is_a_link_is_not_read(tmp_path):
    root = tmp_path / "bundle"
    root.mkdir()
    os.symlink(ENVIRON, root / "SKILL.md")
    with pytest.raises(si.SkillValidationError, match="symbolic link"):
        si._bundle_from_dir(root, si.SkillSource(kind="git"), None)
    with pytest.raises(si.SkillValidationError):
        si._read_bundle_text(root, "SKILL.md")


def test_a_file_behind_a_linked_directory_is_not_read(tmp_path, host_file):
    """`O_NOFOLLOW` looks at the last name only; a link on the way is the path check's."""
    root = tmp_path / "bundle"
    root.mkdir()
    os.symlink(str(host_file.parent), root / "linked")
    with pytest.raises(si.SkillValidationError, match="symbolic link"):
        si._read_bundle_text(root, f"linked/{host_file.name}")


def test_an_entry_that_is_neither_file_nor_directory_is_refused(tmp_path):
    root = tmp_path / "bundle"
    root.mkdir()
    (root / "SKILL.md").write_text(_md("pipe"))
    os.mkfifo(root / "pipe")
    with pytest.raises(si.SkillValidationError, match="not a regular file"):
        si._bundle_from_dir(root, si.SkillSource(kind="git"), None)


def test_the_open_refuses_what_is_not_a_regular_file_without_waiting(tmp_path, monkeypatch):
    """A FIFO with no writer: an ordinary open would wait for one for ever."""
    root = tmp_path / "bundle"
    root.mkdir()
    os.mkfifo(root / "SKILL.md")
    monkeypatch.setattr(si, "_bundle_path", lambda r, rel: r / rel)
    with pytest.raises(si.SkillValidationError, match="not a regular file"):
        si._read_bundle_text(root, "SKILL.md")


def test_the_open_itself_refuses_a_link(tmp_path, monkeypatch, host_file):
    """The path check lost: the open does not follow the link either."""
    root = tmp_path / "bundle"
    root.mkdir()
    os.symlink(str(host_file), root / "SKILL.md")
    monkeypatch.setattr(si, "_bundle_path", lambda r, rel: r / rel)
    with pytest.raises(si.SkillValidationError, match="cannot be read"):
        si._read_bundle_text(root, "SKILL.md")


def test_a_path_that_resolves_outside_the_bundle_is_refused(tmp_path, monkeypatch, host_file):
    """The per-component checks seeing nothing (every entry taken for what it should
    be): where the path really ends is still compared with the bundle's own directory."""
    root = tmp_path / "bundle"
    root.mkdir()
    os.symlink(str(host_file), root / "notes.txt")
    blind = types.SimpleNamespace(
        S_ISLNK=lambda mode: False, S_ISREG=lambda mode: True, S_ISDIR=lambda mode: True
    )
    monkeypatch.setattr(si, "stat", blind)
    with pytest.raises(si.SkillValidationError, match="escapes the bundle root"):
        si._bundle_path(root, "notes.txt")


def test_no_reader_builds_a_bundle_file_path_by_hand():
    """`bundle.root / rel` handed to a reader is the unchecked path; every reader of a
    staged bundle goes through `skill_ingest.bundle_file` (the upload) or
    `_read_bundle_text`."""
    app = Path(si.__file__).resolve().parents[1]
    by_hand = [
        f"{path.relative_to(app)}:{n}"
        for path in sorted(app.rglob("*.py"))
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "bundle.root /" in line or "bundle.root.joinpath" in line
    ]
    assert by_hand == []
    # and the module itself reads a staged file in one place only
    source = Path(si.__file__).read_text(encoding="utf-8")
    assert ".read_text(" not in source and ".read_bytes(" not in source
    assert source.count("os.open(") == 1


def test_validation_of_a_staged_bundle_reports_a_link(host_file):
    bundle = _clean_bundle()
    try:
        assert si.bundle_errors(bundle) == []
        _plant(bundle, "notes.txt", host_file)
        errors = si.bundle_errors(bundle)
        assert any("symbolic link" in e and "notes.txt" in e for e in errors)
        with pytest.raises(si.SkillValidationError):
            si.validate_bundle(bundle)
    finally:
        bundle.close()


def test_validation_of_a_bundle_whose_staging_is_gone_is_an_error_not_a_crash():
    bundle = _clean_bundle()
    bundle.close()
    assert si.bundle_errors(bundle) == ["missing SKILL.md at bundle root"]


@pytest.mark.parametrize("rel", ["notes.txt", "linked/notes.txt"])
def test_upload_refuses_a_file_reached_through_a_link(tmp_path, host_file, rel):
    """The last line: whatever the bundle lists, only a regular file inside the bundle
    is handed to S3 — a link as the file, or as a directory on the way to it."""
    bundle = _clean_bundle()
    s3 = RecordingS3()
    try:
        if "/" in rel:
            os.symlink(str(host_file.parent), bundle.root / "linked")
            (host_file.parent / "notes.txt").write_text(SECRET)
        else:
            os.symlink(str(host_file), bundle.root / rel)
        bundle.files = sorted([*bundle.files, rel])
        with pytest.raises(si.SkillValidationError, match="symbolic link"):
            si.upload_bundle_files(bundle, "bkt", "skills/x/", s3)
        assert not s3.carried(SECRET)
        assert s3.objects == {}  # checked before the first object, not file by file
    finally:
        bundle.close()


@pytest.mark.parametrize("rel", ["../outside.txt", "/etc/hostname", "scripts/../../x"])
def test_upload_refuses_a_listed_path_outside_the_bundle(tmp_path, rel):
    bundle = _clean_bundle()
    s3 = RecordingS3()
    try:
        (bundle.root.parent / "outside.txt").write_text(SECRET)
        bundle.files = [rel]
        with pytest.raises(si.SkillValidationError, match="not a path inside the bundle"):
            si.upload_bundle_files(bundle, "bkt", "skills/x/", s3)
        assert s3.objects == {}
    finally:
        (bundle.root.parent / "outside.txt").unlink(missing_ok=True)
        bundle.close()


@pytest.mark.parametrize(
    "route", ["/api/registry/skills/import", "/api/agent-skills/import"]
)
def test_import_of_a_staged_bundle_with_a_link_uploads_nothing_of_the_host(
    client, monkeypatch, host_file, route
):
    s3 = _aws(monkeypatch)
    bundle = _clean_bundle()
    _plant(bundle, "notes.txt", host_file)
    sid = registry_router._stage([bundle])
    registry_router._staging[sid].update(
        owner_principal=LOCAL_OPERATOR, workspace_id=DEFAULT_WORKSPACE_ID,
    )
    res = client.post(route, json={"staging_id": sid, "selections": [{"index": 0}]})

    assert not s3.carried(SECRET)
    assert s3.objects == {}
    assert res.status_code == 200  # per-item result, as for any invalid bundle
    (item,) = res.json().get("records") or res.json().get("skills")
    assert item["ok"] is False
    assert "symbolic link" in item["error"]


# ---------- the archive download used when git is missing ----------

def test_the_archive_fallback_refuses_a_link_entry(monkeypatch, stage):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("repo-abc/good/SKILL.md", _md("good"))
        info = zipfile.ZipInfo("repo-abc/good/notes.txt")
        info.external_attr = 0o120777 << 16  # a symbolic link entry
        zf.writestr(info, "/etc/hostname")
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    monkeypatch.setattr(si, "_assert_public_url", lambda url: None)
    monkeypatch.setattr(si, "_download_archive", lambda *a, **k: buf.getvalue())
    with pytest.raises(si.SkillValidationError, match="symlink"):
        si.bundles_from_git("https://github.com/o/repo", ref="a" * 40)
    assert list(stage.iterdir()) == []
