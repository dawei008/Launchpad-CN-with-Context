"""Skill ingestion pipeline — acquire skill bundles from diverse sources and
converge them into one ``SkillBundle`` abstraction the registry console uploads
to S3.

AWS Agent Registry stores skill definition and SKILL.md data in the
``agentSkillsDefinition`` descriptor; Launchpad's Registry adapter exposes the
stable ``skillDefinition`` / ``skillMd`` inline contract to this layer. The
multi-file bundle lives in ``s3://{artifacts_bucket}/skills/{name}/`` and the
deploy-time packager (``deployer/zip_runtime.py``) downloads the whole prefix.
This module is the producer side: every source resolves to a staging directory
and metadata, validated once, before the registry console
uploads the files and creates the record.

The acquirer seam (``bundle_from_*``): every source — pasted text, a zip, a git
shallow clone, a url fetch — is a function returning the same ``SkillBundle``.
"""

import io
import ipaddress
import logging
import os
import re
import shutil
import socket
import stat
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, Literal
from urllib.parse import quote, urlparse, urlunparse

import httpx
import yaml

from app.core.build_env import ambient_env
from app.core.errors import AppError, redacted_error
from app.core.secret_mask import clip_tail, mask
from app.schemas.skill_path import SKILL_NAME_PATTERN
from app.services import s3_sweep
from app.services.public_fetch import is_public_address

_logger = logging.getLogger("launchpad.registry")

# Shared caps — the single source of truth for skill limits. The deploy-time
# consumer (deployer/zip_runtime.py) imports SKILL_BUNDLE_MAX_BYTES so producer
# and consumer never drift.
SKILL_MD_MAX_BYTES = 102_400  # Registry descriptor data cap
SKILL_BUNDLE_MAX_BYTES = 50 * 1024 * 1024  # per-skill S3 bundle cap
SKILL_FILE_COUNT_MAX = 200
# The longest frontmatter description a bundle may carry. The local registry
# does not check it; `bundle_errors` refuses a longer one before the upload.
SKILL_DESCRIPTION_MAX_CHARS = 1024
SKILL_NAME_RE = re.compile(rf"^{SKILL_NAME_PATTERN}$")

_DEFAULT_VERSION = "0.1.0"
_CHUNK = 1024 * 1024
_EXCERPT_CHARS = 4000

# Repo-scale caps for the git-missing archive fallback: the downloaded archive
# is a WHOLE repository, not one skill bundle, so the per-bundle caps don't
# apply at extraction time (validate_bundle enforces them per skill afterwards,
# exactly like the git-clone path). Zip-bomb protection stays, just repo-sized.
_REPO_FILE_COUNT_MAX = 20_000
_REPO_MAX_BYTES = 500 * 1024 * 1024


class SkillValidationError(AppError):
    """A bundle failed validation (bad content, unsafe archive, oversize …).

    Subclasses AppError so it flows through the standard error envelope as a
    422; callers doing per-item import catch it to report failures individually.
    """

    def __init__(self, message: str, detail: Any = None):
        super().__init__("registry.skill_invalid", message, detail=detail, status_code=422)


class GitCloneTimeoutError(SkillValidationError):
    """The repository did not arrive within the clone's time limit. From the China
    regions a public git host answers, but slowly: a repository of more than about
    100 KB does not make it (measured on a console host). The limit stays, so
    that a request never hangs on a host that sends nothing; the answer says what works
    instead — the same skill uploaded as a zip, which never leaves the region.

    Nobody is made to wait the whole limit for that answer: the clone is given
    up as soon as it is plain the repository will not arrive — ``unreachable``, nothing
    accepted a connection at the host's address (``_host_answers``), or ``slow``, the host
    delivered less than ``_GIT_MIN_BYTES_PER_S`` for ``_GIT_SLOW_SECONDS`` in a row
    (``_git_clone``). The code and what to do instead are the same in all three."""

    def __init__(self, why: str = "timeout") -> None:
        if why == "unreachable":
            said = f"nothing answered at the repository's host within {_GIT_CONNECT_TIMEOUT_S}s"
            detail = {"connect_timeout_seconds": _GIT_CONNECT_TIMEOUT_S}
        elif why == "slow":
            said = (
                f"git clone was given up: the repository's host delivered less than "
                f"{_GIT_MIN_BYTES_PER_S // 1000} kB/s for {_GIT_SLOW_SECONDS}s"
            )
            detail = {
                "slow_seconds": _GIT_SLOW_SECONDS,
                "min_bytes_per_second": _GIT_MIN_BYTES_PER_S,
            }
        else:
            said = f"git clone timed out after {_GIT_CLONE_TIMEOUT_S}s"
            detail = {"timeout_seconds": _GIT_CLONE_TIMEOUT_S}
        AppError.__init__(
            self,
            "registry.git_clone_timeout",
            f"{said}: the repository's host is slow "
            "or unreachable from this server. Download the repository on your own machine "
            "and import the skill as a zip instead",
            detail=detail,
            status_code=422,
        )


class GitUnavailableError(AppError):
    """Raised when a git import needs the ``git`` CLI but it is not installed and
    the host has no archive-download fallback. Carries the install hint so the
    frontend can offer an auto-install action or show the manual command.
    """

    def __init__(self, host: str, *, too_old: str | None = None):
        install = git_install_info()
        if too_old:
            message = (
                f"the git on the server ({too_old}) is older than {MIN_GIT_VERSION_TEXT}, "
                "which an import needs so that git connects to the address that was "
                f"checked, and '{host}' is not a known archive-download host — upgrade git "
                "to import from it"
            )
        else:
            message = (
                f"git is not installed on the server and '{host}' is not a known "
                f"archive-download host — install git to import from it ({install['hint']})"
            )
        super().__init__(
            "registry.git_unavailable", message,
            detail={"host": host, "install": install, "git_too_old": too_old},
            status_code=503,
        )


# Hosts whose HTTPS archive endpoint lets us import without the git CLI. Keep in
# sync with _archive_request below and the capabilities.fallback_hosts field.
GIT_ARCHIVE_HOSTS = ("github.com", "gitlab.com", "gitee.com", "bitbucket.org")

# Restricting to https keeps token handling and SSRF surface simple. Tests widen
# this to include file:// so a local repo fixture can exercise the clone path.
_ALLOWED_GIT_SCHEMES = ("https://",)

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_TOKEN_MAX_CHARS = 512
_TOKEN_RE = re.compile(rf"[\x21-\x7e]{{1,{_TOKEN_MAX_CHARS}}}")

_GIT_CLONE_TIMEOUT_S = 60
# A clone that will plainly not arrive is given up long before that limit
# (`GitCloneTimeoutError`): no connection accepted at the host's address in this many
# seconds, or less than this many bytes a second for this many seconds in a row.
_GIT_CONNECT_TIMEOUT_S = 5
_GIT_SLOW_SECONDS = 8
_GIT_MIN_BYTES_PER_S = 100_000
_GIT_INSTALL_TIMEOUT_S = 120
_STDERR_TAIL_CHARS = 2000


@dataclass
class SkillSource:
    """Provenance stamped into ``skillDefinition.inlineContent.source``."""

    kind: Literal["inline", "zip", "git", "url", "sample"]
    url: str | None = None
    ref: str | None = None
    subdir: str | None = None
    imported_at: str = ""  # ISO8601 UTC, stamped at registration time
    # Full commit SHA the files actually came from. ``ref`` is what the operator
    # asked for and may be a branch, which moves; this is what they got. Skills
    # become deployable code, so without it there is no way to say which revision
    # a deployed agent is carrying. None on a record that does not carry it.
    commit: str | None = None


@dataclass
class SkillBundle:
    """A skill staged on local disk plus the metadata the registry needs.

    ``root`` holds ``SKILL.md`` at its top level (after any unwrapping) and any
    supporting files. The owning ``TemporaryDirectory`` is kept alive via
    ``_tmp`` so the staging directory survives between the inspect and import
    requests; ``close()`` releases it.
    """

    root: Path
    name: str
    description: str
    version: str
    files: list[str]  # POSIX-relative paths under root, sorted
    skill_md: str
    source: SkillSource
    _tmp: TemporaryDirectory | None = field(default=None, repr=False, compare=False)

    def close(self) -> None:
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None


def parse_frontmatter(markdown: str) -> dict[str, Any]:
    """Parse a leading ``---`` YAML frontmatter block; ``{}`` when absent/broken.

    Shared with the registry router's import path.
    """
    if not markdown.startswith("---"):
        return {}
    try:
        _, frontmatter, _ = markdown.split("---", 2)
    except ValueError:
        return {}
    try:
        loaded = yaml.safe_load(frontmatter)
    except yaml.YAMLError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


# ---------- acquirers (return a bundle whose files are already on disk) ----------

def bundle_from_inline(skill_md: str) -> SkillBundle:
    """A single-file bundle from raw SKILL.md text (the paste path)."""
    tmp = TemporaryDirectory(prefix="skill-inline-")
    root = Path(tmp.name)
    (root / "SKILL.md").write_text(skill_md, encoding="utf-8")
    return _bundle_from_dir(root, SkillSource(kind="inline"), tmp)


def bundle_from_zip(data: bytes) -> SkillBundle:
    """Extract a zip bundle safely, unwrap a single top-level dir, and describe
    it. Raises SkillValidationError on any archive-safety violation (bad zip,
    absolute/traversal paths, symlinks, zip bomb, file-count overflow)."""
    tmp = TemporaryDirectory(prefix="skill-zip-")
    try:
        _extract_zip_safely(data, Path(tmp.name))
        root = _unwrap_single_top_dir(Path(tmp.name))
        return _bundle_from_dir(root, SkillSource(kind="zip"), tmp)
    except BaseException:
        tmp.cleanup()
        raise


def bundles_from_git(
    url: str,
    ref: str | None = None,
    subdir: str | None = None,
    token: str | None = None,
) -> list[SkillBundle]:
    """Acquire one or more skill bundles from an https git repository.

    When the ``git`` CLI is present, shallow-clones the repo (``--depth 1``,
    optional ``--branch ref``, ``GIT_TERMINAL_PROMPT=0``, 60s timeout); an
    optional token is injected into the clone URL as
    ``https://x-access-token:{token}@…`` and redacted from every error/log.
    When git is missing, falls back to downloading the host's HTTPS archive zip
    for the known hosts in :data:`GIT_ARCHIVE_HOSTS` (token via Authorization
    header); any other host raises :class:`GitUnavailableError`.

    The materialized tree is scanned (after applying ``subdir``) for every
    ``SKILL.md``; each hit becomes a bundle rooted at that file's directory, so a
    monorepo yields multiple bundles. All bundles share the one staging dir —
    only the first owns it, so ``close()`` on it tears down the whole tree once.
    """
    if not url or not str(url).startswith(_ALLOWED_GIT_SCHEMES):
        raise SkillValidationError("git import requires an https:// repository URL")
    if token and not (isinstance(token, str) and _TOKEN_RE.fullmatch(token)):
        # it becomes part of an address (git) or a header (the archive download): one
        # line of visible ASCII, no spaces, and never echoed back
        raise SkillValidationError(
            f"the access token must be 1–{_TOKEN_MAX_CHARS} visible ASCII characters "
            "without spaces"
        )
    # SSRF parity with the url/archive paths; file:// (tests-only scheme) has no
    # host to judge, so the guard applies to real https URLs only. The addresses it
    # judged are the ones git is pinned to below — the name is resolved this once.
    https = str(url).startswith("https://")
    addresses = _assert_public_url(url) if https else []

    tmp = TemporaryDirectory(prefix="skill-git-")
    try:
        available, version = git_available()
        too_old = None
        if available and https and not _git_pins_addresses(version):
            # the probe is remembered: look again before refusing, git may have been upgraded
            available, version = git_available(refresh=True)
        if available and https and not _git_pins_addresses(version):
            # an older git ignores the pin below without a word, and would resolve the
            # name a second time on its own: it is not used for a repository on a host
            available, too_old = False, version or "unknown version"
        if available:
            pin = None
            if https:
                # git would resolve the name itself: it is told to connect to the
                # addresses that were judged instead (`_git_clone`)
                parsed = urlparse(url)
                host = (parsed.hostname or "").lower()
                port = parsed.port if parsed.port is not None else 443
                if host not in addresses:  # an address literal has nothing to resolve
                    pin = (host, port, addresses)
                if not _host_answers(addresses, port):
                    raise GitCloneTimeoutError("unreachable")
            commit = _git_clone(url, ref, token, Path(tmp.name), pin=pin)
            base = Path(tmp.name)
        else:
            base = _archive_fallback(url, ref, token, Path(tmp.name), git_too_old=too_old)
            commit = ref  # guaranteed to be a SHA by _archive_fallback
        return _scan_git_bundles(base, tmp, url, ref, subdir, commit)
    except BaseException:
        tmp.cleanup()
        raise


def bundle_from_url(url: str) -> SkillBundle:
    """Acquire a single skill bundle from a direct https URL.

    The body is downloaded with a 60s timeout and the per-skill 50MB cap (this
    is one skill bundle, not a repo). A zip response — detected by content-type,
    a ``.zip`` path, or the ``PK\\x03\\x04`` magic — goes through the same safe
    extractor as an upload; anything else is treated as raw ``SKILL.md`` text
    (utf-8; an undecodable body is rejected). The stored source is stamped
    ``kind="url"`` regardless of which branch produced the files.
    """
    if not url or not url.startswith("https://"):
        raise SkillValidationError("url import requires an https:// URL")
    data, content_type = _fetch_url(url, max_bytes=SKILL_BUNDLE_MAX_BYTES)
    if _looks_like_zip(url, content_type, data):
        bundle = bundle_from_zip(data)  # per-skill caps apply (it IS one bundle)
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillValidationError(
                "URL body is neither a zip archive nor valid UTF-8 SKILL.md text"
            ) from exc
        bundle = bundle_from_inline(text)
    bundle.source = SkillSource(kind="url", url=url)
    return bundle


def bundle_from_source(source: dict[str, Any]) -> SkillBundle:
    """Reconstruct a single owned bundle from a stored ``skillDefinition.source``
    dict (reimport path). ``url`` sources fetch afresh; ``git`` sources re-clone
    and, because ``source.subdir`` pins the recorded skill's directory in a
    monorepo, resolve to exactly one bundle (the one rooted at that subdir)."""
    kind = source.get("kind")
    url = source.get("url") or ""
    if kind == "url":
        return bundle_from_url(url)
    if kind == "git":
        subdir = source.get("subdir") or None
        bundles = bundles_from_git(url=url, ref=source.get("ref") or None, subdir=subdir)
        return _single_bundle(bundles, subdir)
    raise SkillValidationError(f"cannot reimport a '{kind}' source")


def _single_bundle(bundles: list[SkillBundle], subdir: str | None) -> SkillBundle:
    """Pick the one bundle a reimport expects. Zero → error (defensive; the
    scanner normally raises first). Several → the one rooted at the recorded
    subdir wins; staging-dir ownership is moved onto it so ``close()`` still
    tears the whole shared tree down exactly once."""
    if not bundles:
        raise SkillValidationError("no skill found at the recorded source")
    if len(bundles) == 1:
        return bundles[0]
    chosen = next((b for b in bundles if (b.source.subdir or None) == subdir), None)
    if chosen is None:
        for b in bundles:
            b.close()
        raise SkillValidationError(
            "recorded source resolves to multiple skills — cannot reimport unambiguously"
        )
    for b in bundles:  # transfer staging ownership onto the chosen bundle
        if b is not chosen and b._tmp is not None:
            chosen._tmp, b._tmp = b._tmp, None
    return chosen


def _looks_like_zip(url: str, content_type: str, data: bytes) -> bool:
    ct = (content_type or "").lower()
    if "application/zip" in ct or "application/x-zip" in ct:
        return True
    if urlparse(url).path.lower().endswith(".zip"):
        return True
    return data[:4] == b"PK\x03\x04"


# ---------- validation ----------

def bundle_errors(bundle: SkillBundle) -> list[str]:
    """Content-level validation errors (empty list = valid). Used by inspect to
    report per-skill status; ``validate_bundle`` raises on the same set."""
    errors: list[str] = []
    # The staged tree is looked at again here (an import runs minutes after its inspect):
    # a link in it is reported before anything is sized, read or uploaded.
    try:
        sizes = _regular_file_sizes(bundle.root, "the skill bundle")
    except SkillValidationError as exc:
        return [exc.message]
    except FileNotFoundError:
        sizes = {}  # the staging directory is gone: reported as a missing SKILL.md
    if "SKILL.md" not in sizes:
        errors.append("missing SKILL.md at bundle root")
    else:
        md_bytes = sizes["SKILL.md"]
        if md_bytes > SKILL_MD_MAX_BYTES:
            errors.append(
                f"SKILL.md is {md_bytes} bytes — exceeds the {SKILL_MD_MAX_BYTES} byte limit"
            )
    if len(bundle.description) > SKILL_DESCRIPTION_MAX_CHARS:
        errors.append(
            f"frontmatter description is {len(bundle.description)} chars — AWS rejects "
            f"skillMd descriptions over {SKILL_DESCRIPTION_MAX_CHARS} chars"
        )
    if len(bundle.files) > SKILL_FILE_COUNT_MAX:
        errors.append(f"{len(bundle.files)} files — exceeds the {SKILL_FILE_COUNT_MAX} file limit")
    total = sum(sizes.values())
    if total > SKILL_BUNDLE_MAX_BYTES:
        errors.append(f"bundle is {total} bytes — exceeds the {SKILL_BUNDLE_MAX_BYTES} byte limit")
    return errors


def validate_bundle(bundle: SkillBundle) -> None:
    """Raise SkillValidationError if the bundle is not importable."""
    errors = bundle_errors(bundle)
    if errors:
        raise SkillValidationError("; ".join(errors), detail=errors)


# ---------- internals ----------

def _bundle_from_dir(
    root: Path, source: SkillSource, tmp: TemporaryDirectory | None
) -> SkillBundle:
    # Refuses a tree that holds a link before any file of it is opened; SKILL.md is
    # then read as a regular file of the bundle and nothing else.
    files = sorted(_regular_file_sizes(root, "the skill bundle"))
    skill_md = _read_bundle_text(root, "SKILL.md") if "SKILL.md" in files else ""
    meta = parse_frontmatter(skill_md)
    return SkillBundle(
        root=root,
        name=str(meta.get("name", "") or "").strip(),
        description=str(meta.get("description", "") or "").strip(),
        version=str(meta.get("version", "") or "").strip() or _DEFAULT_VERSION,
        files=files,
        skill_md=skill_md,
        source=source,
        _tmp=tmp,
    )


def _unwrap_single_top_dir(root: Path) -> Path:
    """Descend into a lone wrapper directory (e.g. GitHub archive ``repo-ref/``)
    when the root has no SKILL.md but its single top-level entry is a directory
    that does."""
    if (root / "SKILL.md").is_file():
        return root
    entries = list(root.iterdir())
    if len(entries) == 1 and entries[0].is_dir() and (entries[0] / "SKILL.md").is_file():
        return entries[0]
    return root


def _extract_zip_safely(
    data: bytes,
    dest: Path,
    *,
    max_files: int | None = None,
    max_bytes: int | None = None,
) -> None:
    """Extract every file entry into ``dest`` while enforcing archive safety:
    reject symlinks, absolute paths, and ``..`` traversal; cap file count; and
    abort mid-stream once actually-decompressed bytes exceed ``max_bytes``
    (defends against a zip bomb that lies about its declared sizes). Defaults
    are the per-skill bundle caps; the repo archive fallback passes repo-scale
    caps since per-skill limits are enforced later by validate_bundle."""
    if max_files is None:
        max_files = SKILL_FILE_COUNT_MAX
    if max_bytes is None:
        max_bytes = SKILL_BUNDLE_MAX_BYTES
    dest_root = dest.resolve()
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillValidationError("uploaded file is not a valid zip archive") from exc

    total = 0
    count = 0
    with archive as zf:
        for info in zf.infolist():
            name = info.filename
            if _is_symlink(info):
                raise SkillValidationError(f"zip entry '{name}' is a symlink — refused")
            _reject_unsafe_name(name)
            if info.is_dir():
                continue
            target = (dest / name).resolve()
            if not _is_within(target, dest_root):
                raise SkillValidationError(f"zip entry '{name}' escapes the bundle root")
            count += 1
            if count > max_files:
                raise SkillValidationError(f"zip has more than {max_files} files")
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as out:
                while True:
                    chunk = src.read(_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise SkillValidationError(
                            f"bundle exceeds the {max_bytes} byte uncompressed limit"
                        )
                    out.write(chunk)


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


def _reject_unsafe_name(name: str) -> None:
    norm = name.replace("\\", "/")
    if norm.startswith("/"):
        raise SkillValidationError(f"zip entry '{name}' uses an absolute path")
    if len(norm) >= 2 and norm[1] == ":":  # Windows drive letter (C:/...)
        raise SkillValidationError(f"zip entry '{name}' uses an absolute path")
    if ".." in PurePosixPath(norm).parts:
        raise SkillValidationError(f"zip entry '{name}' escapes the bundle root")


def _is_within(target: Path, root: Path) -> bool:
    return target == root or root in target.parents


# ---------- symbolic links: a member's tree never tells the backend what to read ----------
#
# Every source is a tree a member chose. A link in it is a path the member wrote and the
# backend would open — `SKILL.md -> /proc/self/environ` would make an inspect answer quote the
# backend's environment, a bundle file linked to a host file would be uploaded with the skill.
# So no link is followed and none is accepted, wherever it points (inside the tree too:
# the target is the member's to change with the next commit): the import is refused as a
# whole, with the paths named.

_LINKS_NAMED = 5  # paths quoted in the message; the detail carries more
_LINKS_LISTED = 200
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)  # opening a FIFO must not hang the request


def _clip(path: str) -> str:
    name = mask(path)  # a name out of the member's repository: masked before it is cut
    return name if len(name) <= 120 else f"{name[:117]}..."


def _is_utf8(path: str) -> bool:
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _links_refused(paths: list[str], what: str) -> SkillValidationError:
    listed = sorted(paths)
    count = "a symbolic link" if len(listed) == 1 else f"{len(listed)} symbolic links"
    shown = ", ".join(f"'{_clip(p)}'" for p in listed[:_LINKS_NAMED])
    more = f" and {len(listed) - _LINKS_NAMED} more" if len(listed) > _LINKS_NAMED else ""
    return SkillValidationError(
        f"{what} contains {count} ({shown}{more}) — refused: a skill import never "
        "follows a symbolic link, wherever it points. Replace each link with the file "
        "or directory it stands for and import again.",
        detail={"symlinks": [_clip(p) for p in listed[:_LINKS_LISTED]], "count": len(listed)},
    )


def _regular_file_sizes(root: Path, what: str) -> dict[str, int]:
    """``{POSIX-relative path: size}`` of every regular file under ``root``.

    Walks without following anything (``lstat`` semantics throughout) and raises
    SkillValidationError when the tree holds a symbolic link — to a file, to a directory
    or to nothing — or any other entry that is neither a regular file nor a directory.
    ``what`` names the tree in the message ("the repository", "the skill bundle")."""
    if stat.S_ISLNK(os.lstat(root).st_mode):
        raise _links_refused(["."], what)
    sizes: dict[str, int] = {}
    links: list[str] = []
    special: list[str] = []
    pending = [(root, "")]
    try:
        while pending:
            directory, prefix = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    rel = f"{prefix}{entry.name}"
                    mode = entry.stat(follow_symlinks=False).st_mode
                    if stat.S_ISLNK(mode):
                        links.append(rel)
                    elif stat.S_ISDIR(mode):
                        pending.append((Path(entry.path), f"{rel}/"))
                    elif stat.S_ISREG(mode):
                        sizes[rel] = entry.stat(follow_symlinks=False).st_size
                    else:
                        special.append(rel)
    except OSError as exc:
        # e.g. a path longer than the system allows: a refusal, not a server error
        raise SkillValidationError(
            f"{what} cannot be read ({exc.strerror or type(exc).__name__}) — refused"
        ) from None
    # A name that is not UTF-8 cannot be listed in an answer or stored in a record
    # (the listing carries it as lone surrogates); said here instead of failing there.
    unsayable = sorted(p for p in (*sizes, *links, *special) if not _is_utf8(p))
    if unsayable:
        shown = unsayable[0].encode("utf-8", errors="replace").decode("utf-8")
        raise SkillValidationError(
            f"{what} contains a file name that is not valid UTF-8 ('{_clip(shown)}') — refused"
        )
    if links:
        raise _links_refused(links, what)
    if special:
        raise SkillValidationError(
            f"{what} contains an entry that is not a regular file "
            f"('{_clip(sorted(special)[0])}') — refused"
        )
    return sizes


def _bundle_path(root: Path, rel: str) -> Path:
    """The on-disk path of one bundle file, checked: ``rel`` is a relative path without
    ``..``, no component on the way is a symbolic link, the file itself is a regular file,
    and its real path is inside the real ``root``. Raises SkillValidationError otherwise."""
    parts = PurePosixPath(rel).parts
    if not parts or PurePosixPath(rel).is_absolute() or ".." in parts:
        raise SkillValidationError(f"bundle file '{_clip(rel)}' is not a path inside the bundle")
    current = root
    for i, part in enumerate(parts):
        current = current / part
        try:
            mode = os.lstat(current).st_mode
        except OSError:
            raise SkillValidationError(
                f"bundle file '{_clip(rel)}' is not in the staged bundle"
            ) from None
        if stat.S_ISLNK(mode):
            raise _links_refused(["/".join(parts[: i + 1])], "the skill bundle")
        expected = stat.S_ISREG if i == len(parts) - 1 else stat.S_ISDIR
        if not expected(mode):
            raise SkillValidationError(f"bundle file '{_clip(rel)}' is not a regular file")
    real_root = os.path.realpath(root)
    if os.path.commonpath([real_root, os.path.realpath(current)]) != real_root:
        raise SkillValidationError(f"bundle file '{_clip(rel)}' escapes the bundle root")
    return current


def _read_bundle_text(root: Path, rel: str) -> str:
    """Text of one bundle file. The path is checked (:func:`_bundle_path`) and the open
    itself refuses a link (``O_NOFOLLOW``) and anything that is not a regular file."""
    path = _bundle_path(root, rel)
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK)
    except OSError:
        raise SkillValidationError(f"bundle file '{_clip(rel)}' cannot be read") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise SkillValidationError(f"bundle file '{_clip(rel)}' is not a regular file")
        return handle.read().decode("utf-8", errors="replace")


def bundle_file(bundle: SkillBundle, rel: str) -> str:
    """Path of one of ``bundle.files`` for a reader that takes a path (the S3 upload).
    Never join the root and the name by hand: this refuses a link and a path outside
    the bundle (:func:`_bundle_path`)."""
    return str(_bundle_path(bundle.root, rel))


def _git_tree_symlinks(repo: Path, env: dict[str, str] | None = None) -> list[str]:
    """Paths of every symbolic link (mode 120000) in the cloned commit's tree.

    Read from the commit, not from disk: with ``core.symlinks=false`` a link is checked
    out as a regular file and cannot be told from one afterwards. Has to run before
    ``.git`` is removed. Unlike the commit SHA this is not best-effort — a tree that
    cannot be listed is refused."""
    unreadable = SkillValidationError(
        "could not check the repository for symbolic links — refused"
    )
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "ls-tree", "-r", "-z", "--full-tree", "HEAD"],
            capture_output=True, timeout=_GIT_CLONE_TIMEOUT_S, env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        raise unreadable from None
    if proc.returncode != 0:
        # No commit was checked out (an empty repository, a remote HEAD that names no
        # branch): there is no tree, and nothing on disk to read. Anything else is refused.
        with os.scandir(repo) as entries:
            if all(entry.name == ".git" for entry in entries):
                return []
        raise unreadable
    links: list[str] = []
    for entry in proc.stdout.split(b"\0"):
        if not entry:
            continue
        meta, tab, path = entry.partition(b"\t")
        if not tab:
            raise unreadable
        if meta.split(b" ", 1)[0] == b"120000":
            links.append(path.decode("utf-8", errors="replace"))
    return links


# ---------- git acquirer internals ----------

# `http.curloptResolve` — git 2.37. The host image (Ubuntu 24.04) ships 2.43.
MIN_GIT_VERSION = (2, 37)
MIN_GIT_VERSION_TEXT = "2.37"


def _git_pins_addresses(version: str | None) -> bool:
    found = re.match(r"(\d+)\.(\d+)", version or "")
    return bool(found) and (int(found[1]), int(found[2])) >= MIN_GIT_VERSION


def _git_clone(
    url: str, ref: str | None, token: str | None, dst: Path,
    *, pin: tuple[str, int, list[str]] | None = None,
) -> str | None:
    """Shallow-clone into ``dst`` (already an empty dir) and drop ``.git``.

    Returns the resolved commit SHA. It has to be read here: ``.git`` is removed at
    the end of this function, and that is the only place the SHA exists.

    Never prompts (``GIT_TERMINAL_PROMPT=0``); a non-zero exit raises
    SkillValidationError with the token redacted from the message, and a clone that does
    not finish in time raises GitCloneTimeoutError (``registry.git_clone_timeout``: what
    to do instead).

    ``http.followRedirects=false``: the public-address check runs on the
    host the member typed, but it is git that makes the request, and by default git
    follows a redirect of its first request — to an internal address, if the public host
    says so. A repository that has moved is imported from its new address.

    ``pin`` = (host, port, addresses): the addresses the public-address check judged for
    the host. git is told to use them (``http.curloptResolve``) instead of resolving the
    name a second time — between the check and the clone a name can change its answer
    (DNS rebinding) from a public address to an internal one."""
    clone_url = _inject_token(url, token)
    # core.symlinks=false: git writes a link in the repository as a small regular file
    # holding the target path — no link is ever created in the staging directory.
    cmd = ["git", "-c", "http.followRedirects=false", "-c", "core.symlinks=false"]
    # a host that trickles is not waited on for the whole limit: git ends the transfer
    # itself once it has been this slow for this long (`_GIT_TOO_SLOW_RE`)
    cmd += ["-c", f"http.lowSpeedLimit={_GIT_MIN_BYTES_PER_S}",
            "-c", f"http.lowSpeedTime={_GIT_SLOW_SECONDS}"]
    if pin:
        host, port, addresses = pin
        listed = ",".join(f"[{a}]" if ":" in a else a for a in addresses)
        cmd += ["-c", f"http.curloptResolve={host}:{port}:{listed}"]
    cmd += ["clone", "--depth", "1"]
    if ref:
        cmd += ["--branch", ref]
    # '--' ends git option parsing so a crafted url can never be read as a git
    # option (url is https-validated already; ref is consumed as --branch's
    # value regardless of leading dashes — this is belt-and-suspenders).
    cmd += ["--", clone_url, str(dst)]
    with TemporaryDirectory(prefix="skill-git-home-") as home:
        env = _git_env(home)
        try:
            # URL/ref remain single argv values and '--' terminates git option parsing.
            proc = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
                cmd, capture_output=True, text=True, timeout=_GIT_CLONE_TIMEOUT_S, env=env
            )
        except subprocess.TimeoutExpired:
            raise GitCloneTimeoutError from None
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            if _GIT_TOO_SLOW_RE.search(detail):
                raise GitCloneTimeoutError("slow")
            hint = _REDIRECT_HINT if _REDIRECT_STATUS_RE.search(detail) else ""
            raise SkillValidationError(f"git clone failed: {_redact(detail, token)}{hint}")
        commit = _git_head_sha(dst, env)
        links = _git_tree_symlinks(dst, env)
    shutil.rmtree(dst / ".git", ignore_errors=True)
    if links:
        raise _links_refused(links, "the repository")
    return commit


# git's (curl's) words for a transfer it ended under `http.lowSpeedLimit` / `lowSpeedTime`
_GIT_TOO_SLOW_RE = re.compile(r"Operation too slow\. Less than \d+ bytes/sec")
# git's words for a redirect it was told not to follow
_REDIRECT_STATUS_RE = re.compile(r"returned error: 30[12378]\b")
_REDIRECT_HINT = (
    " — the repository answered with a redirect, which is not followed: give the address "
    "it redirects to (a renamed repository's new address; on GitLab the address ending "
    "in .git)"
)


_PROXY_VARIABLES = ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")


def _host_answers(addresses: list[str], port: int) -> bool:
    """Whether anything accepts a connection at one of the addresses the public-address
    check judged, asked for at most ``_GIT_CONNECT_TIMEOUT_S`` seconds in all (every
    address at once). git has no limit of its own for this: on a host that drops what it
    is sent, a clone sits out the whole ``_GIT_CLONE_TIMEOUT_S`` before it says so.

    Not asked — the answer is yes — where git would go through a proxy from the
    environment: it is the proxy that connects then, not this server."""
    if any(name in ambient_env() for name in _PROXY_VARIABLES):
        return True
    pool = ThreadPoolExecutor(max_workers=max(1, len(addresses)))
    try:
        attempts = [pool.submit(_connects, address, port) for address in addresses]
        return any(done.result() for done in as_completed(attempts))
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _connects(address: str, port: int) -> bool:
    try:
        with socket.create_connection((address, port), timeout=_GIT_CONNECT_TIMEOUT_S):
            return True
    except OSError:
        return False


def _git_env(home: str) -> dict[str, str]:
    """What ``git`` runs with when the repository is one a member named.

    Not the backend's environment (it holds the built-in administrator's password and
    the AWS credentials — ``core/build_env``), and nothing of the host account's own:
    ``HOME`` is ``home``, an empty directory, so ``~/.netrc`` (curl would send its
    credentials to whatever host answers 401), ``~/.gitconfig`` and ``~/.git-credentials``
    are not there, and the global and system configuration are switched off — a
    credential helper, a ``url.<base>.insteadOf`` rule or a proxy set there would act on
    an address the member chose. Only the transports the product accepts
    (``_ALLOWED_GIT_SCHEMES``) are allowed, whatever the repository asks for, and nothing
    prompts."""
    return {
        **ambient_env(),
        "HOME": home,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_ALLOW_PROTOCOL": ":".join(s.split("://")[0] for s in _ALLOWED_GIT_SCHEMES),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "GCM_INTERACTIVE": "never",
    }


def _git_head_sha(repo: Path, env: dict[str, str]) -> str | None:
    """`git rev-parse HEAD` in a freshly cloned tree.

    Best-effort: a missing SHA degrades the record to ref-only provenance rather
    than failing an otherwise good import. Callers that need immutability check the
    result.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10, env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    sha = (proc.stdout or "").strip()
    return sha if proc.returncode == 0 and _COMMIT_SHA_RE.match(sha) else None


def _archive_fallback(
    url: str, ref: str | None, token: str | None, dst: Path,
    *, git_too_old: str | None = None,
) -> Path:
    """The path without a usable git (missing, or ``git_too_old``: older than
    ``MIN_GIT_VERSION``): download the host archive zip and extract into ``dst``.
    Returns the tree root (the archive's single wrapper dir stripped). Raises
    GitUnavailableError for hosts without a known archive endpoint."""
    host, owner, repo = _parse_repo(url)
    if host not in GIT_ARCHIVE_HOSTS:
        raise GitUnavailableError(host, too_old=git_too_old)
    # A skill becomes deployable code, so its source has to be immutable. This
    # endpoint serves `…/zip/<ref>` and the only place a SHA could surface is the
    # wrapper directory name, which is `repo-<branch>` for a branch — so it can
    # only be immutable when the caller already named a commit. Checked after the
    # host check so an unsupported host still reports the more fundamental problem.
    if not (ref and _COMMIT_SHA_RE.match(ref)):
        if git_too_old:
            why = f"the one on the server is {git_too_old}, older than {MIN_GIT_VERSION_TEXT}"
            fix = "Upgrade git on the server"
        else:
            why = "none is installed"
            fix = "Install git on the server (POST /api/registry/skills/capabilities/git-install)"
        raise SkillValidationError(
            f"a git import must resolve to an immutable commit. Without a usable git CLI ({why}) "
            "this host can only download an archive of a named ref "
            f"({ref or 'the default branch'}), which can move. {fix}, or pass a full "
            "40-character commit SHA as the ref."
        )
    archive_url, headers = _archive_request(host, owner, repo, ref, token)
    # The archive is a WHOLE repo, so cap the download at repo scale too — using
    # the per-skill 50MB cap here would reject large monorepos before extraction
    # even though extraction allows repo scale (mirrors the per-skill/repo split).
    try:
        data = _download_archive(archive_url, headers, max_bytes=_REPO_MAX_BYTES)
    except SkillValidationError as exc:
        # HEAD.zip resolves the default branch reliably only on github; elsewhere
        # a missing ref is the likely cause of a download failure — say so.
        if ref is None and host != "github.com":
            raise SkillValidationError(
                f"{exc.message} — for {host} without the git CLI, specify a "
                "branch or tag (ref)"
            ) from exc
        raise
    _extract_zip_safely(data, dst, max_files=_REPO_FILE_COUNT_MAX, max_bytes=_REPO_MAX_BYTES)
    return _strip_wrapper_dir(dst)


def _scan_git_bundles(
    base: Path,
    tmp: TemporaryDirectory,
    url: str,
    ref: str | None,
    subdir: str | None,
    commit: str | None = None,
) -> list[SkillBundle]:
    """Find every SKILL.md under ``base`` (after applying ``subdir``) and build a
    bundle per hit. Only the first bundle owns ``tmp`` so the shared staging dir
    is cleaned up exactly once. Zero hits → SkillValidationError."""
    base_root = base.resolve()
    # The whole materialized tree, whichever way it got here (clone or archive) and
    # whatever ``subdir`` narrows the scan to: nothing below is read through a link.
    _regular_file_sizes(base_root, "the repository")
    scan_root = base_root
    if subdir:
        scan_root = (base / subdir).resolve()
        if not _is_within(scan_root, base_root) or not scan_root.is_dir():
            raise SkillValidationError(f"subdir '{subdir}' not found in the repository")

    hits = sorted(p for p in scan_root.rglob("SKILL.md") if p.is_file())
    if not hits:
        where = f" under '{subdir}'" if subdir else ""
        raise SkillValidationError(f"no SKILL.md found in the repository{where}")

    redacted_url = _redact_url(url)
    bundles: list[SkillBundle] = []
    for i, md_path in enumerate(hits):
        root = md_path.parent
        rel = root.relative_to(base_root).as_posix()
        source = SkillSource(
            kind="git",
            url=redacted_url,
            ref=ref,
            subdir=None if rel == "." else rel,
            commit=commit,
        )
        bundles.append(_bundle_from_dir(root, source, tmp if i == 0 else None))
    return bundles


def _strip_wrapper_dir(base: Path) -> Path:
    """A host archive wraps everything in a single ``repo-ref/`` dir; descend into
    it so subdir/scan see repo contents at top level."""
    entries = list(base.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return base


def _parse_repo(url: str) -> tuple[str, str, str]:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        raise SkillValidationError("cannot parse owner/repo from the git URL")
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    return host, owner, repo


def _archive_request(
    host: str, owner: str, repo: str, ref: str | None, token: str | None
) -> tuple[str, dict[str, str]]:
    """Build the archive zip URL + headers per host. ``HEAD`` resolves to the
    default branch on every supported host."""
    r = ref or "HEAD"
    if host == "github.com":
        url = f"https://github.com/{owner}/{repo}/archive/{r}.zip"
    elif host in ("gitlab.com", "gitee.com"):
        url = f"https://{host}/{owner}/{repo}/-/archive/{r}/{repo}-{r}.zip"
    elif host == "bitbucket.org":
        url = f"https://bitbucket.org/{owner}/{repo}/get/{r}.zip"
    else:  # unreachable: _archive_fallback filters unknown hosts first
        raise GitUnavailableError(host)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return url, headers


_BLOCKED_URL_HOSTS = ("localhost", "metadata.google.internal")
# The host as it is written in the address: DNS labels or an IPv4 literal, or a bracketed
# IPv6 literal, with an optional port. Nothing percent-encoded: `127.0.0.%31` does not
# resolve for Python, and curl (inside git) decodes it to 127.0.0.1 and connects.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?"
_HOSTPORT_RE = re.compile(rf"(?:{_LABEL}(?:\.{_LABEL})*|\[[0-9A-Fa-f:.]+\])(?::[0-9]{{1,5}})?")


def _assert_public_url(url: str) -> list[str]:
    """SSRF guard for the url acquirer + archive fallback: refuse non-web schemes
    and hosts that resolve to a non-public address (loopback, RFC1918 private,
    link-local incl. the 169.254.169.254 cloud-metadata endpoint, reserved,
    multicast). The host is *resolved* and the ACTUAL IPs judged so decimal/hex/
    IPv6 encodings and DNS names pointing at private ranges can't slip through.
    A host that does not resolve is refused. Returns the addresses it judged, so the
    client can be held to them.
    The judgement of one address is ``public_fetch.is_public_address``. Applied on the
    initial request and every redirect hop (see :class:`_GuardingTransport`). The name is
    not resolved again after this: the httpx transport connects to the first address returned here
    (it is given its own transport, so it never uses a proxy from the environment), and
    git is pinned to all of them (``_git_clone``) — unless a proxy is configured in the
    environment, which git would use and which resolves the name itself."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
    except ValueError:  # an unbalanced `[`: not an address at all
        raise SkillValidationError(f"refusing to fetch a malformed URL: {url!r}") from None
    if parsed.scheme not in ("http", "https") or not host:
        raise SkillValidationError(f"refusing to fetch a non-web URL: {url}")
    try:
        port = parsed.port
    except ValueError:
        port = 0
    if port is not None and not 0 < port < 65536:
        raise SkillValidationError(f"refusing to fetch from a port that is not one: {url}")
    # What is judged below must be what the client connects to. The client may read the
    # address differently from `urlparse` (curl decodes a percent-encoded host, takes a
    # backslash for a slash), so the host must be written plainly.
    hostport = parsed.netloc.rpartition("@")[2]
    if "\\" in url or not url.isprintable() or " " in url or not _HOSTPORT_RE.fullmatch(hostport):
        raise SkillValidationError(
            f"refusing to fetch from a host that is not written as a plain name or address: "
            f"{hostport!r}"
        )
    if host in _BLOCKED_URL_HOSTS or host.endswith((".internal", ".localhost")):
        raise SkillValidationError(f"refusing to fetch from an internal host: {host}")
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
        addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    except (OSError, ValueError):
        addresses = []
    if not addresses:
        # a host this check cannot resolve is not one it has judged: the client is
        # never left to resolve it on its own
        raise SkillValidationError(f"the host '{host}' does not resolve")
    if any(not is_public_address(ip) for ip in addresses):
        raise SkillValidationError(
            f"refusing to fetch from a non-public address (host '{host}')"
        )
    return list(dict.fromkeys(str(ip) for ip in addresses))  # what was judged, in order


class _GuardingTransport(httpx.BaseTransport):
    """Wraps the default transport so :func:`_assert_public_url` runs on the
    initial request AND every redirect hop — httpx routes each hop through the
    transport, so this closes the redirect-based SSRF that a one-shot pre-check
    would miss, while keeping ``follow_redirects=True`` (the github→codeload
    archive redirect still works). Each hop then connects to the address that was
    judged (the ``Host`` header and the TLS server name stay the host's), so the name
    is not resolved a second time. The inner transport must not keep connections
    alive (``_download_transport``): a connection is found again by address, and a
    second host on the same address would ride the first one's TLS session unverified."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        addresses = _assert_public_url(str(request.url))
        host = request.url.host
        if host in addresses:  # an address literal: nothing to resolve
            return self._inner.handle_request(request)
        # Connect to the address that was judged, not to whatever the name answers a
        # moment later (DNS rebinding). A COPY of the request goes there — its `Host`
        # header and its TLS server name are still the host's — and the caller's request
        # stays as it was: httpx decides from it whether a redirect leaves the origin
        # (and so whether `Authorization` may follow), and reports errors by its URL.
        pinned = httpx.Request(
            request.method, request.url.copy_with(host=addresses[0]),
            headers=request.headers, stream=request.stream,
            extensions={**request.extensions, "sni_hostname": host},
        )
        return self._inner.handle_request(pinned)

    def close(self) -> None:
        self._inner.close()


def _download_transport() -> httpx.BaseTransport:
    """The guarded transport of a download: every hop checked and pinned, one connection
    per request (see :class:`_GuardingTransport`)."""
    return _GuardingTransport(
        httpx.HTTPTransport(limits=httpx.Limits(max_keepalive_connections=0)))


def _stream_download(
    url: str, headers: dict[str, str], max_bytes: int
) -> tuple[bytes, str]:
    """Stream a GET with a 60s timeout, aborting once ``max_bytes`` bytes have
    arrived (streamed cap, not post-hoc). Every request hop is SSRF-guarded via
    the guarding transport. Returns (body, content-type)."""
    buf = bytearray()
    content_type = ""
    try:
        transport = _download_transport()
        with httpx.Client(
            timeout=60.0, follow_redirects=True, transport=transport
        ) as client, client.stream("GET", url, headers=headers) as resp:
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "")
            for chunk in resp.iter_bytes(_CHUNK):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise SkillValidationError(
                        f"download exceeds the {max_bytes} byte limit"
                    )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise SkillValidationError(f"failed to download: {exc}") from exc
    return bytes(buf), content_type


def _download_archive(
    url: str, headers: dict[str, str], max_bytes: int = SKILL_BUNDLE_MAX_BYTES
) -> bytes:
    """Download a repo archive zip; content-type is irrelevant here (always a
    zip), so only the bytes are returned."""
    data, _ = _stream_download(url, headers, max_bytes)
    return data


def _fetch_url(url: str, max_bytes: int = SKILL_BUNDLE_MAX_BYTES) -> tuple[bytes, str]:
    """Downloader seam for the url acquirer — returns (body, content-type) so
    ``bundle_from_url`` can tell a zip archive from a raw SKILL.md."""
    return _stream_download(url, {}, max_bytes)


def _inject_token(url: str, token: str | None) -> str:
    """``url`` with the token as its password. The token is a member's text going into
    the authority of the address: percent-encoded whole, so an ``@``, ``/``, ``?`` or
    ``#`` in it cannot end the user-info part early and name another host — the host
    git connects to is the one that was checked, whatever the token says."""
    if not token:
        return url
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return urlunparse(
        parsed._replace(netloc=f"x-access-token:{quote(token, safe='')}@{host}"))


_USERINFO_RE = re.compile(r"://[^/\s@]+@")


def _redact(text: str, token: str | None) -> str:
    """Mask the injected token AND any ``scheme://user:pass@`` credentials that a
    user may have pasted into the URL field, so neither ends up in an error line
    (git usually masks the password itself, but not every version/host does)."""
    if not text:
        return text
    if token:
        text = text.replace(token, "***").replace(quote(token, safe=""), "***")
    return _USERINFO_RE.sub("://***@", text)


def _redact_url(url: str) -> str:
    """Strip any embedded userinfo (defensive — the token is passed separately,
    not in the URL) so no credential is stamped into the stored source."""
    parsed = urlparse(url)
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        parsed = parsed._replace(netloc=host)
    return urlunparse(parsed)


# ---------- git environment: probe, capabilities, install ----------

# Cached git probe; None until first probed. install_git() invalidates it after a
# successful install so the next capabilities read reflects the new binary.
_git_probe: dict[str, Any] | None = None

_PACKAGE_MANAGERS: tuple[tuple[str, list[str]], ...] = (
    ("apt-get", ["apt-get", "install", "-y", "git"]),
    ("dnf", ["dnf", "install", "-y", "git"]),
    ("yum", ["yum", "install", "-y", "git"]),
    ("apk", ["apk", "add", "git"]),
    ("brew", ["brew", "install", "git"]),
)


def git_available(refresh: bool = False) -> tuple[bool, str | None]:
    """(available, version) for the ``git`` CLI, memoized. ``version`` is the
    numeric part of ``git --version`` (e.g. ``"2.43.0"``) or None."""
    global _git_probe
    if _git_probe is None or refresh:
        path = shutil.which("git")
        version: str | None = None
        if path:
            try:
                # shutil.which supplies the executable; no command shell is involved.
                out = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
                    [path, "--version"], capture_output=True, text=True, timeout=10,
                    env=ambient_env(),
                )
                raw = (out.stdout or "").strip()
                version = raw.replace("git version ", "").strip() or None
            except (OSError, subprocess.SubprocessError):
                version = None
        _git_probe = {"available": bool(path), "version": version}
    return _git_probe["available"], _git_probe["version"]


def _detect_package_manager() -> tuple[str | None, list[str] | None]:
    for name, args in _PACKAGE_MANAGERS:
        if shutil.which(name):
            return name, args
    return None, None


def _has_root_or_sudo() -> bool:
    if getattr(os, "geteuid", lambda: 1)() == 0:
        return True
    if not shutil.which("sudo"):
        return False
    try:
        return subprocess.run(
            ["sudo", "-n", "true"], capture_output=True, timeout=10, env=ambient_env()
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _install_hint(pm: str | None, needs_root: bool) -> str:
    if pm is None:
        return (
            "no supported package manager (apt-get/dnf/yum/apk/brew) found — "
            "install git manually: https://git-scm.com/downloads"
        )
    args = dict(_PACKAGE_MANAGERS)[pm]
    cmd = " ".join(args)
    return f"sudo {cmd}" if needs_root else cmd


def git_install_info() -> dict[str, Any]:
    """The ``install`` sub-object shared by capabilities and GitUnavailableError.
    ``auto_installable`` is true only when a package manager is present AND we
    have the privilege to use it (root, passwordless sudo, or brew which needs
    neither)."""
    pm, _ = _detect_package_manager()
    needs_root = pm not in (None, "brew")
    has_priv = _has_root_or_sudo() if needs_root else pm is not None
    return {
        "auto_installable": pm is not None and has_priv,
        "package_manager": pm,
        "hint": _install_hint(pm, needs_root),
    }


def git_capabilities() -> dict[str, Any]:
    available, version = git_available()
    if available and not _git_pins_addresses(version):
        # the probe is remembered: look again before telling the console the git is too
        # old, it may have been upgraded since
        available, version = git_available(refresh=True)
    return {
        "available": available,
        "version": version,
        # whether an https repository can be cloned with it (`MIN_GIT_VERSION`): an
        # older git cannot be held to the address that was checked
        "usable": available and _git_pins_addresses(version),
        "min_version": MIN_GIT_VERSION_TEXT,
        "fallback_hosts": list(GIT_ARCHIVE_HOSTS),
        "install": git_install_info(),
    }


def install_git() -> dict[str, Any]:
    """Explicit, user-triggered best-effort install via the detected package
    manager (non-interactive, ``sudo -n`` when not root, 120s timeout). Never
    attempts when not auto_installable — returns the manual hint instead. On
    success invalidates the probe cache and returns the new version."""
    info = git_install_info()
    pm = info["package_manager"]
    if not info["auto_installable"]:
        _logger.info("git-install requested but not auto-installable (pm=%s)", pm)
        return {"ok": False, "hint": info["hint"], "package_manager": pm}

    args = dict(_PACKAGE_MANAGERS)[pm]
    is_root = getattr(os, "geteuid", lambda: 1)() == 0
    cmd = args if (pm == "brew" or is_root) else ["sudo", "-n", *args]
    _logger.info("git-install invoked: %s", " ".join(cmd))
    try:
        # cmd comes from the fixed package-manager table; no shell is involved.
        proc = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
            cmd, capture_output=True, text=True, timeout=_GIT_INSTALL_TIMEOUT_S,
            env=ambient_env(),  # keeps PATH and the proxy settings a package manager needs
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"install timed out after {_GIT_INSTALL_TIMEOUT_S}s",
                "hint": info["hint"]}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": clip_tail(str(exc), _STDERR_TAIL_CHARS),
                "hint": info["hint"]}

    if proc.returncode != 0:
        tail = clip_tail((proc.stderr or proc.stdout or "").strip(), _STDERR_TAIL_CHARS)
        _logger.warning("git-install failed (rc=%s)", proc.returncode)
        return {"ok": False, "error": tail, "hint": info["hint"]}

    available, version = git_available(refresh=True)
    if not available:
        tail = clip_tail((proc.stdout or "").strip(), _STDERR_TAIL_CHARS)
        return {"ok": False, "error": tail or "git still not found after install",
                "hint": info["hint"]}
    _logger.info("git-install succeeded: git %s", version)
    return {"ok": True, "git_version": version}


def upload_bundle_files(
    bundle: SkillBundle,
    bucket: str,
    prefix: str,
    s3: Any,
    *,
    uploaded: list[str] | None = None,
) -> list[str]:
    """Upload every file under ``bundle.root`` to ``{prefix}{rel}``. Keys are
    appended to ``uploaded`` AS they land so a mid-batch failure leaves the
    caller an exact cleanup list. Shared by the registry funnel and the
    attach-without-record path (/api/agent-skills)."""
    keys = uploaded if uploaded is not None else []
    # every path is checked before the first object is written (a refusal uploads nothing)
    paths = [(rel, bundle_file(bundle, rel)) for rel in bundle.files]
    for rel, path in paths:
        key = f"{prefix}{rel}"
        s3.upload_file(path, bucket, key)
        keys.append(key)
    return keys


def _delete_keys(s3: Any, bucket: str, keys: list[str]) -> None:
    """Best-effort orphan cleanup after a failed upload / registration: the caller re-raises
    its ORIGINAL failure, so nothing here may raise — but a refused key is not silent:
    the shared reporting deleter (`s3_sweep.delete_keys`, `DeleteObjects` with
    its `Errors[]` read) leaves one WARNING line naming the count and the S3 code."""
    if not keys:
        return
    try:
        result = s3_sweep.delete_keys(s3, bucket, keys)
    except Exception as exc:  # noqa: BLE001 — cleanup must never mask the original failure
        _logger.warning("skill_ingest: orphan cleanup of %d key(s) under s3://%s failed: %s",
                        len(keys), bucket, redacted_error(exc))
        return
    if not result.complete:
        _logger.warning("skill_ingest: orphan cleanup under s3://%s left residue: %s",
                        bucket, result.summary())
