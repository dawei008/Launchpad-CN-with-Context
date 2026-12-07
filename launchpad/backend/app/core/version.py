"""The product version: the ``VERSION`` file at the top of the repository.

Launchpad and COA share one version number. It lives in one file, one level above this
product (``<checkout>/VERSION``), and is read from there: it is not a setting, so no
environment variable or config file can make a host report another number. The ``version``
fields of ``pyproject.toml`` and ``frontend/package.json`` are copies kept equal to it by
``tools/release/version.py`` (package managers need a literal there); nothing at run time
reads them.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.core.config import REPO_ROOT

VERSION_FILE = REPO_ROOT.parent / "VERSION"
_VERSION_RE = re.compile(r"[1-9]\d*\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")


def read_version(path: Path = VERSION_FILE) -> str:
    """The version in ``path``: ``X.Y.Z``, no ``v``, no suffix.

    Raises ``RuntimeError`` when the file is missing or holds anything else. There is no
    fallback number: a console that cannot say which release it is should not start.
    """
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise RuntimeError(
            f"cannot read the product version from {path}: {error}. Launchpad runs from a "
            "checkout of the whole repository; the VERSION file sits next to launchpad/."
        ) from error
    if not _VERSION_RE.fullmatch(raw):
        raise RuntimeError(f"{path} must hold a version X.Y.Z (no 'v', no suffix), got {raw!r}")
    return raw


PRODUCT_VERSION = read_version()
