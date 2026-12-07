"""The result of a lint run must not depend on what an earlier run left in mypy's cache.

mypy reads a file's inline configuration (a comment that starts with "mypy:") when it parses the
file. When it checks the file again from a warm cache because one of the file's typed imports
changed, the import errors of that file are reported without the inline configuration, and they are
stored in the cache: every later run repeats them until the cache directory is deleted. A fresh
clone passes and a checkout that has seen two commits fails. So no file switches error codes off in
a comment; untyped packages are named in the `[[tool.mypy.overrides]]` of the project's
pyproject.toml, which holds on every path. Nothing is run here: the sources are read.
"""

from __future__ import annotations

import fnmatch
import pathlib
import re
import subprocess
import tomllib

REPO = pathlib.Path(__file__).resolve().parents[3]
COA = REPO / "coa"
INLINE = re.compile(r"^\s*#\s*mypy\s*:", re.M)
IMPORT = re.compile(r"^(?:import|from)\s+(coa_\w+)[^\n]*", re.M)


def _tracked(pattern: str) -> list[pathlib.Path]:
    listed = subprocess.run(["git", "ls-files", "-z", "--", pattern], cwd=REPO, capture_output=True, text=True, check=True)
    return [REPO / name for name in listed.stdout.split("\0") if name]


def _ignored_when_missing() -> list[str]:
    overrides = tomllib.loads((COA / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["mypy"]["overrides"]
    return [
        module
        for entry in overrides
        if entry.get("ignore_missing_imports") is True
        for module in ([entry["module"]] if isinstance(entry["module"], str) else entry["module"])
    ]


def test_no_python_file_configures_mypy_in_a_comment() -> None:
    files = _tracked("*.py")
    assert len(files) > 500
    found = [path.relative_to(REPO).as_posix() for path in files if INLINE.search(path.read_text(encoding="utf-8", errors="replace"))]
    assert found == [], f"move these to [[tool.mypy.overrides]] in the project's pyproject.toml: {found}"


def test_the_untyped_packages_the_idp_scripts_import_are_named_in_the_overrides() -> None:
    """idp is the one project linted without --ignore-missing-imports: each of our own packages it
    imports is typed (ships py.typed), ignored on that line, or named in the overrides."""
    command = (COA / "idp/project.json").read_text(encoding="utf-8")
    assert "mypy idp/init idp/scripts" in command and "--ignore-missing-imports" not in command
    typed = {path.parent.name for path in _tracked("coa/**/py.typed")}
    patterns = _ignored_when_missing()
    uncovered, seen = [], set()
    for path in [*_tracked("coa/idp/init/*.py"), *_tracked("coa/idp/scripts/*.py")]:
        for match in IMPORT.finditer(path.read_text(encoding="utf-8")):
            package = match.group(1)
            seen.add(package)
            if package in typed or "type: ignore[" in match.group(0):
                continue
            if not any(fnmatch.fnmatchcase(package, pattern) for pattern in patterns):
                uncovered.append((path.name, package))
    assert {"coa_mcp", "coa_authorization", "coa_serve"} <= seen and "coa_serve" in typed
    assert uncovered == []
