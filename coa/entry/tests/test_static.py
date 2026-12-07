import base64
import gzip
import hashlib
import json
import os
import re
from pathlib import Path

import pytest
from coa_entry.notice import NOTICE_HTML
from coa_entry.static import SiteMirror, SiteObject, cache_control, content_type, safe_relative_path

from .conftest import CA_PARAMETER, World, WorldFactory
from .rawhttp import get, raw_request

# A web application's files in the bucket: its page, its assets and an icon. The entry serves none of them.
APP_PAGE = b"<!doctype html><title>Context Ontology Accelerator</title><div id=root></div>"
SCRIPT = b"console.log('coa');" * 200
QUESTIONS = json.dumps({"questions": [{"question": f"question {n}?"} for n in range(120)]}).encode()
RUNTIME_CONFIG = b'{"region": "cn-northwest-1", "stage": "v3"}'
SITE = {
    "index.html": APP_PAGE,
    "assets/index-3f9a1c.js": SCRIPT,
    "favicon.svg": b"<svg/>",
    "runtime-config.json": RUNTIME_CONFIG,
    "questions/ns-1.json": QUESTIONS,
    "downloads/coa-mcp-proxy-src.zip": b"PK\x03\x04",
    "downloads/coa-mcp-proxy-src.zip.sha256": b"ab" * 32 + b"  coa-mcp-proxy-src.zip\n",
    "downloads/readme.html": b"<script>alert(1)</script>",
}
CA_PEM = "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIUTEST\n-----END CERTIFICATE-----"


@pytest.fixture
async def site(make_world: WorldFactory) -> World:
    return await make_world(site=SITE, parameters={CA_PARAMETER: CA_PEM})


# ── the root: a notice, not a page of the product ───────────────────────────


@pytest.mark.parametrize("path", ["/", "/index.html", "/?next=/namespaces"])
async def test_the_root_says_that_the_pages_are_in_the_console(site: World, path: str) -> None:
    response = await site.client.get(path)
    assert response.status == 200
    assert response.headers["Content-Type"] == "text/html; charset=utf-8"
    assert response.headers["Cache-Control"] == "no-cache"
    page = await response.text()
    assert page == NOTICE_HTML
    assert 'lang="zh-CN"' in page and "这里是数据服务的入口，没有网页界面" in page
    assert "Launchpad 控制台" in page and "数据语义" in page
    # Not the page that is in the bucket, and nothing of a web application.
    assert APP_PAGE.decode() not in page and "Context Ontology Accelerator" not in page
    assert "<script" not in page and "<a " not in page and "<form" not in page and "<link" not in page


def test_the_notice_names_no_address() -> None:
    """The entry is deployed before the console and is not told where it is: the page must not guess."""
    assert not re.search(r"https?://|//[a-z0-9]|\b\d{1,3}(\.\d{1,3}){3}\b", NOTICE_HTML)


async def test_the_notice_is_part_of_the_entry_and_needs_no_bucket(make_world: WorldFactory) -> None:
    world = await make_world()  # nothing was ever published
    response = await world.client.get("/")
    assert response.status == 200 and await response.text() == NOTICE_HTML
    assert "Retry-After" not in response.headers
    # The other routes do not depend on the bucket either.
    assert (await world.client.get("/healthz")).status == 200
    assert (await world.client.get("/idp/realms/platform/.well-known/openid-configuration")).status == 200
    # A public file that was not published is absent, not a page.
    for path in ("/runtime-config.json", "/downloads/coa-mcp-proxy-src.zip", "/questions/ns-1.json"):
        assert (await world.client.get(path)).status == 404, path


async def test_the_notice_may_load_and_run_nothing(site: World) -> None:
    response = await site.client.get("/")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Strict-Transport-Security"].startswith("max-age=")
    assert response.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    directives = [part.strip() for part in response.headers["Content-Security-Policy"].split(";")]
    csp = dict(part.split(" ", 1) for part in directives)
    assert set(csp) == {"default-src", "style-src", "base-uri", "frame-ancestors", "form-action"}
    assert csp["default-src"] == csp["base-uri"] == csp["frame-ancestors"] == csp["form-action"] == "'none'"
    # The page's one style block, and only it, is admitted by its hash.
    styles = re.findall(r"<style>(.*?)</style>", await response.text(), flags=re.DOTALL)
    assert len(styles) == 1
    digest = base64.b64encode(hashlib.sha256(styles[0].encode()).digest()).decode()
    assert csp["style-src"] == f"'sha256-{digest}'"


async def test_head_of_the_notice(site: World) -> None:
    head = await site.client.head("/")
    assert head.status == 200 and await head.read() == b""
    assert head.headers["Content-Type"] == "text/html; charset=utf-8"


# ── paths of a web application's pages ──────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/namespaces",
        "/namespaces/ns-1/sources",
        "/playground",
        "/authenticate/?code=abc&state=xyz",
        "/ontology/explorer",
        "/metrics",
        "/mcp",
        "/query-history",
        # Files of the page that is in the bucket.
        "/assets/index-3f9a1c.js",
        "/assets/",
        "/favicon.svg",
        "/index.htm",
        # Public prefixes without the file.
        "/questions/missing.json",
        "/questions/",
        "/downloads/missing.zip",
        "/downloads/",
        "/downloads",
    ],
)
async def test_every_other_path_is_not_found_and_never_a_page(site: World, path: str) -> None:
    response = await site.client.get(path)
    assert response.status == 404
    assert response.headers["Content-Type"].split(";")[0] == "application/json"
    assert await response.json() == {"message": "Not found."}
    assert response.headers["Cache-Control"] == "no-store"


# ── public files ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("path", "type_", "cache", "disposition", "body"),
    [
        ("/runtime-config.json", "application/json", "no-store", None, RUNTIME_CONFIG),
        ("/questions/ns-1.json", "application/json", "no-cache", None, QUESTIONS),
        ("/downloads/coa-mcp-proxy-src.zip", "application/zip", "no-cache", "attachment", b"PK\x03\x04"),
        (
            "/downloads/coa-mcp-proxy-src.zip.sha256",
            "text/plain",
            "no-cache",
            "attachment",
            SITE["downloads/coa-mcp-proxy-src.zip.sha256"],
        ),
    ],
)
async def test_public_files_are_served_with_a_fixed_type_and_cache_policy(
    site: World, path: str, type_: str, cache: str, disposition: str | None, body: bytes
) -> None:
    response = await site.client.get(path)
    assert response.status == 200
    assert response.headers["Content-Type"].split(";")[0] == type_
    assert response.headers["Cache-Control"] == cache
    assert response.headers.get("Content-Disposition") == disposition
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Content-Security-Policy"] == "sandbox; default-src 'none'; frame-ancestors 'none'"
    assert await response.read() == body


async def test_a_file_put_into_the_bucket_is_never_a_page_of_this_origin(site: World) -> None:
    """The sign-in pages are on this origin: an HTML file in the bucket must not run there."""
    response = await site.client.get("/downloads/readme.html")
    assert response.status == 200
    assert response.headers["Content-Type"] == "application/octet-stream"
    assert response.headers["Content-Disposition"] == "attachment"
    assert response.headers["Content-Security-Policy"].startswith("sandbox;")


async def test_large_json_is_served_gzipped_when_accepted(make_world: WorldFactory, tmp_path: Path) -> None:
    class Store:
        def list(self):
            return [SiteObject(name, f'"{len(body)}"', len(body)) for name, body in SITE.items()]

        def download(self, key: str, destination: Path) -> None:
            destination.write_bytes(SITE[key])

    mirror = SiteMirror(store=Store(), directory=tmp_path / "mirror")
    await mirror.refresh()
    assert mirror.root is not None
    assert gzip.decompress((mirror.root / "questions/ns-1.json.gz").read_bytes()) == QUESTIONS
    assert not (mirror.root / "runtime-config.json.gz").exists()  # too small to be worth it
    assert not (mirror.root / "downloads/coa-mcp-proxy-src.zip.gz").exists()  # already compressed

    world = await make_world(env={"ENTRY_SITE_LOCAL_DIR": str(mirror.root)})
    compressed = await world.client.get(
        "/questions/ns-1.json", headers={"Accept-Encoding": "gzip"}, auto_decompress=False
    )
    assert compressed.headers["Content-Encoding"] == "gzip"
    assert compressed.headers["Content-Type"] == "application/json"
    assert gzip.decompress(await compressed.read()) == QUESTIONS
    plain = await world.client.get("/questions/ns-1.json", headers={"Accept-Encoding": "identity"})
    assert "Content-Encoding" not in plain.headers
    # The compressed sibling is an implementation detail, not a downloadable file.
    assert (await world.client.get("/questions/ns-1.json.gz")).status == 404


async def test_conditional_requests_and_head(site: World) -> None:
    first = await site.client.get("/downloads/coa-mcp-proxy-src.zip")
    again = await site.client.get("/downloads/coa-mcp-proxy-src.zip", headers={"If-None-Match": first.headers["ETag"]})
    assert again.status == 304
    head = await site.client.head("/downloads/coa-mcp-proxy-src.zip")
    assert head.status == 200 and await head.read() == b""


@pytest.mark.parametrize("path", ["/", "/index.html", "/runtime-config.json", "/downloads/coa-mcp-proxy-src.zip"])
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
async def test_the_notice_and_the_public_files_are_read_only(site: World, method: str, path: str) -> None:
    response = await site.client.request(method, path)
    assert response.status == 405
    assert response.headers["Allow"] == "GET, HEAD"


@pytest.mark.parametrize(
    "target",
    ["/../../etc/passwd", "/downloads/..%2f..%2fetc/passwd", "/%2e%2e/secret", "/downloads/%00", "/questions/../x"],
)
async def test_traversal_is_refused(site: World, target: str) -> None:
    status, _, body = await raw_request(site.port, get(target))
    assert status == 400
    assert b"root:" not in body


async def test_symlink_out_of_the_site_is_not_followed(make_world: WorldFactory, tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    world = await make_world(site=SITE)
    assert world.site_dir is not None
    (world.site_dir / "downloads" / "leak.txt").symlink_to(secret)
    response = await world.client.get("/downloads/leak.txt")
    assert response.status == 404 and b"top secret" not in await response.read()


async def test_ca_certificate_download(site: World, make_world: WorldFactory) -> None:
    response = await site.client.get("/downloads/coa-entry-ca.pem")
    assert response.status == 200
    assert (await response.text()).strip() == CA_PEM
    assert response.headers["Content-Type"].startswith("application/x-pem-file")
    assert "attachment" in response.headers["Content-Disposition"]

    without = await make_world(site=SITE)
    assert (await without.client.get("/downloads/coa-entry-ca.pem")).status == 404
    leaked = await make_world(
        # Not a key: four made-up characters between the markers a real one would have.
        site=SITE,
        parameters={CA_PARAMETER: "-----BEGIN EC " + "PRIVATE KEY-----\nMHcC\n-----END EC " + "PRIVATE KEY-----"},
    )
    assert (await leaked.client.get("/downloads/coa-entry-ca.pem")).status == 404


async def test_the_ca_certificate_comes_from_the_parameter_not_from_the_bucket(make_world: WorldFactory) -> None:
    world = await make_world(
        site={"downloads/coa-entry-ca.pem": b"not the certificate"}, parameters={CA_PARAMETER: CA_PEM}
    )
    assert (await (await world.client.get("/downloads/coa-entry-ca.pem")).text()).strip() == CA_PEM


# ── the copy of the bucket ──────────────────────────────────────────────────


class MemoryStore:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = dict(objects)
        self.downloads: list[str] = []
        self.fail = False

    def list(self):
        if self.fail:
            raise ConnectionError("s3 unreachable")
        return [SiteObject(key, f'"{hash(body)}"', len(body)) for key, body in self.objects.items()]

    def download(self, key: str, destination: Path) -> None:
        self.downloads.append(key)
        destination.write_bytes(self.objects[key])


async def test_mirror_follows_the_bucket_and_swaps_whole_copies(tmp_path: Path) -> None:
    store = MemoryStore({})
    mirror = SiteMirror(store=store, directory=tmp_path)
    await mirror.refresh()
    assert mirror.root is None  # empty bucket: nothing to serve yet

    store.objects = {"index.html": b"v1", "assets/a.js": b"1"}
    await mirror.refresh()
    first = mirror.root
    assert first is not None and (first / "index.html").read_bytes() == b"v1"

    store.downloads.clear()
    await mirror.refresh()
    assert store.downloads == [] and mirror.root == first  # unchanged listing: no work

    store.objects = {"index.html": b"v2", "assets/b.js": b"2"}
    await mirror.refresh()
    assert mirror.root != first and not first.exists()
    assert (mirror.root / "index.html").read_bytes() == b"v2"
    assert not (mirror.root / "assets/a.js").exists()

    store.fail = True
    await mirror.refresh()
    assert (mirror.root / "index.html").read_bytes() == b"v2"  # keeps serving the last good copy


def test_the_container_check_says_what_its_control_shows() -> None:
    """The two verdicts of entry/scripts/check_image_filesystem.sh about its control name what the control
    is: a root-owned 0755 volume, the one a path the image does not declare gets, where the site cannot be
    mirrored."""
    script = (Path(__file__).parents[1] / "scripts" / "check_image_filesystem.sh").read_text()
    echoes = [line.strip() for line in script.splitlines() if line.strip().startswith("echo ")]
    verdicts = [line for line in echoes if "root-owned" in line]
    assert verdicts == [
        'echo "FAIL: the probe passed on a root-owned 0755 volume; '
        'it would not catch an image that does not declare the mount path" >&2',
        'echo "OK: writable as on Fargate; on the root-owned 0755 control the site cannot be mirrored"',
    ]


def _failures(caplog: pytest.LogCaptureFixture) -> list[dict]:
    return [record.fields for record in caplog.records if record.getMessage() == "site_sync_failed"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere: the directory cannot be made unwritable")
async def test_a_site_directory_that_cannot_be_written_is_said_so_in_the_log_and_recovers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A task volume owned by root, mode 0755, while the entry runs as another user.

    This is the same failure produced with file modes (a parent directory without write permission for the
    test's user); what the volume looks like on Fargate is checked at container level by
    entry/scripts/check_image_filesystem.sh, not here.
    """
    volume = tmp_path / "volume"
    volume.mkdir()
    volume.chmod(0o555)
    store = MemoryStore({"index.html": b"v1", "assets/secret-name.js": b"1"})
    mirror = SiteMirror(store=store, directory=volume / "coa-entry-site")
    try:
        await mirror.refresh()
        assert mirror.root is None  # nothing to serve: `/` answers 503 with the placeholder
        assert _failures(caplog) == [
            {
                "error": "PermissionError",
                "stage": "write",
                "errno": "EACCES",
                "site_dir": str(volume / "coa-entry-site"),
                "path": "site directory",
            }
        ]
    finally:
        volume.chmod(0o755)
    await mirror.refresh()  # the next round succeeds once the directory can be written
    assert mirror.root is not None and (mirror.root / "index.html").read_bytes() == b"v1"


async def test_a_failed_sync_names_no_object_and_no_bucket(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from botocore.exceptions import ClientError

    class Refusing(MemoryStore):
        def list(self) -> list[SiteObject]:
            error = {"Code": "AccessDenied", "Message": "User: arn:aws-cn:sts::… is not authorized on coa-site-bucket"}
            raise ClientError({"Error": error}, "ListObjectsV2")

    mirror = SiteMirror(store=Refusing({}), directory=tmp_path / "m")
    await mirror.refresh()

    class Unwritable(MemoryStore):
        def download(self, key: str, destination: Path) -> None:
            raise OSError(28, "No space left on device", str(destination))

    mirror = SiteMirror(store=Unwritable({"assets/secret-name.js": b"1"}), directory=tmp_path / "m")
    await mirror.refresh()

    class Odd(MemoryStore):
        def download(self, key: str, destination: Path) -> None:
            raise ClientError({"Error": {"Code": "not a code: <coa-site-bucket>"}}, "GetObject")

    mirror = SiteMirror(store=Odd({"index.html": b"1"}), directory=tmp_path / "m")
    await mirror.refresh()

    assert _failures(caplog) == [
        {"error": "ClientError", "stage": "list", "aws_error": "AccessDenied"},
        {
            "error": "OSError",
            "stage": "write",
            "errno": "ENOSPC",
            "site_dir": str(tmp_path / "m"),
            "path": "a file of the site",
        },
        {"error": "ClientError", "stage": "write"},
    ]
    logged = caplog.text + "".join(str(fields) for fields in _failures(caplog))
    assert "secret-name" not in logged and "coa-site-bucket" not in logged and "arn:" not in logged


def _raising(exc: Exception) -> type:
    class Raising(MemoryStore):
        def download(self, key: str, destination: Path) -> None:
            raise exc

    return Raising


class _NotAResponse(Exception):
    def __init__(self, response: object) -> None:
        super().__init__("x")
        self.response = response


class _Hostile(OSError):
    """An exception whose attributes cannot even be read."""

    @property
    def filename(self) -> str:  # type: ignore[override]
        raise RuntimeError("no file name for you")


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        # A file name that is a file descriptor, as os functions report it for fd-based calls (not a path to read).
        (OSError(28, "No space left on device", 7), {"error": "OSError", "errno": "ENOSPC"}),
        (OSError(13, "Permission denied", ["odd"]), {"error": "PermissionError", "errno": "EACCES"}),
        # A `response` whose "Error" is not a mapping (it has no `.get`), or that is no mapping at all.
        (_NotAResponse({"Error": "boom"}), {"error": "_NotAResponse"}),
        (_NotAResponse({"Error": None}), {"error": "_NotAResponse"}),
        (_NotAResponse({"Error": {"Code": 404}}), {"error": "_NotAResponse"}),
        (_NotAResponse("boom"), {"error": "_NotAResponse"}),
        # An errno that is not a number, and an exception that refuses to be inspected.
        (OSError("EACCES", "Permission denied"), {"error": "OSError"}),
        (_Hostile(13, "Permission denied"), {"error": "_Hostile", "errno": "EACCES", "details": "unavailable"}),
    ],
    ids=["fd", "list-filename", "error-str", "error-none", "code-int", "response-str", "errno-str", "hostile"],
)
async def test_an_exception_of_unexpected_shape_is_logged_and_does_not_stop_the_mirror(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, exc: Exception, expected: dict
) -> None:
    """Describing a failure happens inside the handler of that failure: if it raised, the mirror's loop - and
    on the first round the entry's start - would end with it."""
    store = _raising(exc)({"index.html": b"v1"})
    mirror = SiteMirror(store=store, directory=tmp_path / "m")
    await mirror.refresh()  # must not raise
    (fields,) = _failures(caplog)
    site_dir = {"site_dir": str(tmp_path / "m")} if "errno" in expected else {}
    if expected.get("details"):
        site_dir = {}  # nothing after the point of failure is reported
        expected = {key: value for key, value in expected.items() if key != "errno"}
    assert fields == {"stage": "write", **expected, **site_dir}
    # The loop goes on: the next round, with storage working, serves the site.
    mirror = SiteMirror(store=MemoryStore({"index.html": b"v1"}), directory=tmp_path / "m")
    await mirror.refresh()
    assert mirror.root is not None


async def test_the_mirror_itself_survives_a_failure_of_unexpected_shape(tmp_path: Path) -> None:
    """The same instance, as `run` uses it: a round that fails oddly, then a round that works."""
    store = MemoryStore({"index.html": b"v1"})
    mirror = SiteMirror(store=store, directory=tmp_path / "m")
    original = store.download
    store.download = lambda key, destination: (_ for _ in ()).throw(OSError(28, "full", 7))  # type: ignore[method-assign]
    await mirror.refresh()
    assert mirror.root is None
    store.download = original  # type: ignore[method-assign]
    await mirror.refresh()
    assert mirror.root is not None and (mirror.root / "index.html").read_bytes() == b"v1"


async def test_mirror_skips_keys_that_would_escape_the_directory(tmp_path: Path) -> None:
    store = MemoryStore({"index.html": b"ok", "../outside.txt": b"x", "a/../../b": b"x", "/abs": b"x", "dir/": b""})
    mirror = SiteMirror(store=store, directory=tmp_path / "m")
    await mirror.refresh()
    assert store.downloads == ["index.html"]
    assert not (tmp_path / "outside.txt").exists()


def test_safe_relative_path() -> None:
    assert safe_relative_path("assets/a.js") == Path("assets/a.js")
    for bad in ("", "/", "/abs", "a//b", "a/./b", "..", "a/..", "a\\b", "a/\x00"):
        assert safe_relative_path(bad) is None, bad


def test_cache_control_classes() -> None:
    assert cache_control("runtime-config.json") == "no-store"
    assert cache_control("questions/ns-1.json") == "no-cache"
    assert cache_control("downloads/coa-mcp-proxy-src.zip") == "no-cache"
    assert cache_control("questions/runtime-config.json") == "no-cache"


def test_content_types_are_a_fixed_short_list() -> None:
    assert content_type("questions/ns-1.json") == "application/json"
    assert content_type("downloads/x.ZIP") == "application/zip"
    assert content_type("downloads/x.zip.sha256") == "text/plain"
    assert content_type("downloads/ca.pem") == "application/x-pem-file"
    for name in ("downloads/x.html", "downloads/x.svg", "downloads/x.js", "downloads/x.css", "downloads/x", "x.xml"):
        assert content_type(name) == "application/octet-stream", name


async def test_a_path_the_file_system_cannot_hold_is_not_found_like_any_other(site: World) -> None:
    response = await site.client.get("/downloads/" + "a" * 300)
    assert response.status == 404
    deep = await site.client.get("/questions/" + "/".join(["d" * 200] * 30))
    assert deep.status == 404
