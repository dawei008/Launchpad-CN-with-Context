"""What the entry serves by itself: the notice at its root, and a few public files.

Public files are files of a private S3 bucket (or a local directory), mirrored and served read-only.

The site bucket holds what the entry offers without a sign-in: the downloads of the MCP page (``downloads/``),
the optional sample questions of a namespace (``questions/``) and ``runtime-config.json``, the description of
the deployment that tools read. The whole bucket is mirrored; only those paths are served (routing.py), each
with a fixed, short list of content types, so a file put into the bucket is never a page of this origin.
"""

from __future__ import annotations

import asyncio
import errno
import gzip
import logging
import os
import re
import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote

from aiohttp import web

from .backends import BackendRegistry
from .headers import SECURITY_HEADERS
from .notice import NOTICE_CSP, NOTICE_HTML
from .proxying import json_error

logger = logging.getLogger(__name__)

CA_DOWNLOAD_PATH = "/downloads/coa-entry-ca.pem"
RUNTIME_CONFIG_NAME = "runtime-config.json"
DOWNLOADS_PREFIX = "downloads/"

MAX_SITE_BYTES = 512 * 1024 * 1024
MAX_SITE_FILES = 20_000
_GZIP_MIN_BYTES = 1024
_GZIP_SUFFIXES = frozenset({".json", ".txt"})

# What a public file is served as. Anything else is a download of unknown content; nothing is ever HTML,
# a script or a style sheet here, whatever its name says.
_CONTENT_TYPES = {
    ".json": "application/json",
    ".zip": "application/zip",
    ".pem": "application/x-pem-file",
    ".sha256": "text/plain",
    ".txt": "text/plain",
}
_DEFAULT_CONTENT_TYPE = "application/octet-stream"
# A response of this origin that is opened in a browser may load and run nothing.
PUBLIC_FILE_CSP = "sandbox; default-src 'none'; frame-ancestors 'none'"


@dataclass(frozen=True, slots=True)
class SiteObject:
    """One object of the site bucket."""

    key: str
    etag: str
    size: int


class SiteStore(Protocol):
    """Blocking access to the bucket that holds the public files."""

    def list(self) -> Iterable[SiteObject]:
        """All objects under the site prefix, keys relative to it."""
        ...

    def download(self, key: str, destination: Path) -> None:
        """Write one object to ``destination``."""
        ...


def safe_relative_path(key: str) -> Path | None:
    """``key`` as a relative path that stays inside the site directory, or ``None`` if it would not."""
    if not key or key.endswith("/") or key.startswith("/") or "\\" in key or "\x00" in key:
        return None
    parts = key.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return Path(*parts)


class SiteMirror:
    """Local copy of the site bucket, replaced as a whole when the bucket's listing changes."""

    def __init__(self, *, store: SiteStore, directory: Path, refresh_seconds: float = 30.0) -> None:
        """Create a mirror below ``directory``; nothing is downloaded until ``refresh`` or ``run``."""
        self._store = store
        self._directory = directory
        self._refresh_seconds = refresh_seconds
        self._manifest: frozenset[SiteObject] | None = None
        self._generation = 0
        self._root: Path | None = None

    @property
    def root(self) -> Path | None:
        """Directory of the current complete copy, or ``None`` before the first non-empty sync."""
        return self._root

    async def refresh(self) -> None:
        """Compare the bucket listing with the current copy and replace the copy if it differs."""
        loop = asyncio.get_running_loop()
        stage = "list"  # reading the bucket's listing; then "write": copying it below the site directory
        try:
            objects = await loop.run_in_executor(None, lambda: frozenset(self._store.list()))
            if objects == self._manifest:
                return
            if len(objects) > MAX_SITE_FILES or sum(item.size for item in objects) > MAX_SITE_BYTES:
                logger.error("site_too_large", extra={"fields": {"objects": len(objects)}})
                return
            stage = "write"
            new_root = await loop.run_in_executor(None, self._download, objects)
        except Exception as exc:  # noqa: BLE001 - keep serving the previous copy
            logger.warning("site_sync_failed", extra={"fields": self._failure(exc, stage)})
            return
        old_root, self._root, self._manifest = self._root, new_root, objects
        logger.info("site_synced", extra={"fields": {"objects": len(objects)}})
        if old_root is not None and old_root != new_root:
            # Requests already being answered from the old copy hold open file handles; removal is safe.
            await loop.run_in_executor(None, lambda: shutil.rmtree(old_root, ignore_errors=True))

    def _failure(self, exc: Exception, stage: str) -> dict[str, object]:
        """What can be said about a failed sync: enough to tell storage from the local disk, and nothing more.

        Never the exception's text (an AWS error names the bucket and can quote the request) and never an
        object key. For a local failure: the errno, and which of the entry's own directories it was about -
        the configured site directory or the copy being written - or only that it was a file of the site.

        It runs inside the handler of the failure it describes, so it must not raise: an exception here would
        end the mirror's loop (and, on the first round, the entry's start). Whatever cannot be read from the
        exception as expected is left out, and if describing fails altogether the class and the stage remain.
        """
        fields: dict[str, object] = {"error": type(exc).__name__, "stage": stage}
        try:
            fields.update(self._details(exc))
        except Exception:  # noqa: BLE001 - an exception of unexpected shape must not become a second failure
            fields["details"] = "unavailable"
        return fields

    def _details(self, exc: Exception) -> dict[str, object]:
        fields: dict[str, object] = {}
        response = getattr(exc, "response", None)  # botocore's ClientError
        error = response.get("Error") if isinstance(response, dict) else None
        code = error.get("Code") if isinstance(error, dict) else None
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9.]{1,64}", code):
            fields["aws_error"] = code  # AccessDenied, NoSuchBucket, SlowDown, ...
        if isinstance(exc, OSError) and isinstance(exc.errno, int):
            fields["errno"] = errno.errorcode.get(exc.errno, str(exc.errno))
            fields["site_dir"] = str(self._directory)
            # A file name can also be a file descriptor (an int) or anything a caller put there.
            if isinstance(exc.filename, str | bytes | os.PathLike):
                path = Path(os.fsdecode(exc.filename))
                if path == self._directory or path in self._directory.parents:
                    fields["path"] = "site directory"
                elif path.parent == self._directory:
                    fields["path"] = "a copy below the site directory"
                elif self._directory in path.parents:
                    fields["path"] = "a file of the site"
                else:
                    fields["path"] = "outside the site directory"
        return fields

    async def run(self) -> None:
        """Refresh forever; cancel the task to stop."""
        while True:
            await self.refresh()
            await asyncio.sleep(self._refresh_seconds)

    def _download(self, objects: frozenset[SiteObject]) -> Path | None:
        if not objects:
            return None
        self._generation += 1
        target = self._directory / f"site-{self._generation}"
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True)
        try:
            for item in objects:
                relative = safe_relative_path(item.key)
                if relative is None:
                    logger.warning("site_key_skipped", extra={"fields": {"reason": "unsafe key"}})
                    continue
                destination = target / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                self._store.download(item.key, destination)
                _write_gzip_sibling(destination)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
        return target


def _write_gzip_sibling(path: Path) -> None:
    """Store ``<file>.gz`` next to compressible files; aiohttp serves it to clients that accept gzip."""
    if path.suffix.lower() not in _GZIP_SUFFIXES or path.stat().st_size < _GZIP_MIN_BYTES:
        return
    with path.open("rb") as source, gzip.open(f"{path}.gz", "wb", compresslevel=6) as target:
        shutil.copyfileobj(source, target)


class S3SiteStore:
    """``SiteStore`` on Amazon S3 (``s3:ListBucket`` and ``s3:GetObject`` on the site bucket only)."""

    def __init__(self, *, bucket: str, prefix: str, region: str) -> None:
        """Create the store; ``prefix`` is a key prefix without leading or trailing slash, or empty."""
        import boto3  # imported here so tests and tools need no AWS configuration

        self._client = boto3.client("s3", region_name=region)
        self._bucket = bucket
        self._prefix = f"{prefix}/" if prefix else ""

    def list(self) -> Iterable[SiteObject]:
        """All objects under the prefix."""
        paginator = self._client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self._bucket, Prefix=self._prefix):
            for item in page.get("Contents", []):
                key = item["Key"][len(self._prefix) :]
                if key and not key.endswith("/"):
                    yield SiteObject(key=key, etag=item["ETag"], size=int(item["Size"]))

    def download(self, key: str, destination: Path) -> None:
        """Download one object."""
        self._client.download_file(self._bucket, f"{self._prefix}{key}", str(destination))


def notice(request: web.Request) -> web.Response:
    """Answer ``/`` and ``/index.html``: the page that says the product's pages are in the console (notice.py)."""
    if request.method not in ("GET", "HEAD"):
        return json_error(405, "Method not allowed.", headers={"Allow": "GET, HEAD"})
    return web.Response(
        text=NOTICE_HTML,
        content_type="text/html",
        charset="utf-8",
        headers={**SECURITY_HEADERS, "Content-Security-Policy": NOTICE_CSP, "Cache-Control": "no-cache"},
    )


def cache_control(relative: str) -> str:
    """Cache policy: the description of the deployment is never cached, the rest is revalidated."""
    return "no-store" if relative == RUNTIME_CONFIG_NAME else "no-cache"


def content_type(relative: str) -> str:
    """The type a public file is served as: by suffix, from a fixed list."""
    return _CONTENT_TYPES.get(Path(relative).suffix.lower(), _DEFAULT_CONTENT_TYPE)


class PublicFiles:
    """Serves the public files of the site copy, and the CA certificate from the deployment's parameter."""

    def __init__(self, *, root: Callable[[], Path | None], registry: BackendRegistry) -> None:
        """Create the handler; ``root`` returns the directory to serve from, or ``None`` when there is none yet."""
        self._root = root
        self._registry = registry
        self._headers = {**SECURITY_HEADERS, "Content-Security-Policy": PUBLIC_FILE_CSP}

    async def handle(self, request: web.Request, raw_path: str) -> web.StreamResponse:
        """Serve the file ``raw_path`` names, or answer 404: there is no fallback to any other file."""
        if request.method not in ("GET", "HEAD"):
            return json_error(405, "Method not allowed.", headers={"Allow": "GET, HEAD"})
        if raw_path == CA_DOWNLOAD_PATH:
            return self._ca_certificate()

        root = self._root()
        relative = safe_relative_path(unquote(raw_path).lstrip("/"))
        if root is None or relative is None:
            return json_error(404, "Not found.", headers=self._headers)
        candidate = root / relative
        # Never hand out the precompressed siblings by name, and never follow a link out of the copy.
        try:
            is_site_file = (
                candidate.suffix != ".gz" and candidate.is_file() and candidate.resolve().is_relative_to(root.resolve())
            )
        except OSError:  # e.g. a path component longer than the file system allows
            is_site_file = False
        if not is_site_file:
            return json_error(404, "Not found.", headers=self._headers)
        name = relative.as_posix()
        headers = {**self._headers, "Cache-Control": cache_control(name), "Content-Type": content_type(name)}
        if name.startswith(DOWNLOADS_PREFIX):
            headers["Content-Disposition"] = "attachment"
        return web.FileResponse(candidate, headers=headers)

    def _ca_certificate(self) -> web.Response:
        pem = self._registry.current.ca_certificate_pem
        if pem is None:
            return json_error(404, "The CA certificate is not published.")
        return web.Response(
            text=pem,
            content_type="application/x-pem-file",
            headers={
                **self._headers,
                "Cache-Control": "no-cache",
                "Content-Disposition": 'attachment; filename="coa-entry-ca.pem"',
            },
        )
