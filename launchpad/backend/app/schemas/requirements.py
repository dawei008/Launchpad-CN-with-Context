"""Pin validation for caller-supplied pip requirements.

User `requirements` are concatenated into the list that the deploy pipeline
installs, so an unpinned entry means the artifact is whatever the index happened
to serve at build time — and can change under a rebuild without any spec change.
This module is the one definition of "pinned", used by the `AgentSpec`
validator.

What counts as pinned: `name==1.2.3` (extras and environment markers allowed), and
nothing else.

Everything else is refused — including `>=`, `~=`, `<`, `!=`, `==1.2.*` and a bare
name, all of which resolve differently over time. A direct reference (`name @ <url>`)
is refused whatever it points at: the platform installs
from its own package index only. A hash-pinned URL would make the build host request an
address a member chose — loopback, link-local, the VPC — and report in the job record
whether it answered; a VCS reference can never deploy at all, because the install is
hash-checked (`pip --require-hashes`) and a repository has no hash.
So is anything that is not ONE requirement: an entry is a line of a file
`uv` reads, and `requirement_line` keeps line breaks, options (`-r`, `--index-url`),
`${NAME}` expansion and continuations out of that file.

Deliberately **not** applied to the platform's own requirement lists
(`base_requirements()`, `a2a_base_requirements()`).
Those keep ranges on purpose, and reproducibility for the whole set comes from
the hashed lockfile the package stage generates, not from hand-pinned ranges.
"""

import re
import subprocess
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement

from app.core.build_env import build_env
from app.core.runtime_target import TARGET_PYTHON as _TARGET_PYTHON
from app.core.runtime_target import uv_platform as _uv_platform
from app.core.secret_mask import clip_tail

# Longer than any requirement (a name, its extras, a version and a marker); the cap
# keeps a pathological entry (thousands of nested parentheses) away from the parser.
MAX_ENTRY_LENGTH = 1000
# A name that ends like an archive, with no version after it, is a file path to `uv`.
_ARCHIVE_SUFFIXES = (".whl", ".zip", ".tar.gz", ".tgz", ".tar.bz2", ".tbz", ".tar.xz",
                     ".txz", ".tar.zst", ".tar.lz", ".tar.lzma", ".tar")
# In a requirements file, whitespace followed by `#` starts a comment and whitespace
# followed by `-` starts an option. PEP 508 allows neither outside a quoted marker value,
# and no marker anybody writes needs one inside.
_COMMENT_OR_OPTION_RE = re.compile(r"\s[#-]")

REQUIRED_FORM = "pin it as name==version (e.g. requests==2.32.3)"


def requirement_line(entry: str) -> Requirement:
    """`entry` parsed as exactly ONE PEP 508 requirement, or `ValueError` saying why not.

    What a member types here ends up as a line of a file `uv` reads, and a requirements
    file is more than a list of names: a line break starts another line, a leading `-`
    is an option (`-r <file>` includes any file the backend can read, `--index-url`
    changes where packages come from), `${NAME}` is replaced from the environment and a
    trailing backslash joins the next line, and `name @ <address>` makes `uv` fetch that
    address or open that path. None of that is a requirement, so the whole
    entry — not the part before a `;` — must parse as one, and the characters that mean
    something only to the file format are refused outright. This is the ONE definition:
    the `AgentSpec` validator, the uploaded `requirements.txt` parser and every writer of
    a file handed to `uv` (`requirements_file_text`) go through it.
    """
    if not isinstance(entry, str) or not entry.strip():
        raise ValueError("an empty entry is not a requirement")
    if len(entry) > MAX_ENTRY_LENGTH:
        raise ValueError(f"longer than {MAX_ENTRY_LENGTH} characters")
    if not entry.isascii() or not entry.isprintable():
        raise ValueError(
            "a requirement is one line of printable ASCII — line breaks, tabs and "
            "control characters are refused"
        )
    for char, why in (("$", "nothing is expanded from the environment"),
                      ("\\", "a line cannot be continued")):
        if char in entry:
            raise ValueError(f"the character {char!r} is refused — {why}")
    if _COMMENT_OR_OPTION_RE.search(entry):
        raise ValueError("comments and options are refused — write the requirement alone")
    try:
        requirement = Requirement(entry)
    except InvalidRequirement as exc:
        raise ValueError(f"not a requirement ({str(exc).splitlines()[0]})") from exc
    except Exception as exc:  # noqa: BLE001 — whatever the parser trips on is a refusal
        raise ValueError(f"not a requirement ({type(exc).__name__})") from exc
    if requirement.url:
        # asked of the PARSED requirement: `pkg@file:/abs`, `pkg @ /abs` and `pkg @ ./x`
        # carry no `://` for a string sniff to see, and `uv` opens them all
        raise ValueError(
            "a direct URL, a VCS reference or a local path is refused — the platform "
            "installs from its own package index only"
        )
    if not requirement.specifier and requirement.name.lower().endswith(_ARCHIVE_SUFFIXES):
        raise ValueError("a file name is not a requirement — name an index package")
    return requirement


def requirements_file_text(lines: Iterable[str]) -> str:
    """The content of a requirements file for `uv`: each line checked by
    `requirement_line` — the platform's own lists as well as a member's entries — so a
    file with anything but requirements in it is never written, whoever calls."""
    checked: list[str] = []
    for line in lines:
        try:
            requirement_line(line)
        except ValueError as exc:
            raise ValueError(f"requirement {line!r} was refused: {exc}") from exc
        checked.append(line)
    return "\n".join(checked) + "\n"


def is_pinned(entry: str) -> bool:
    """Whether `entry` is one requirement naming exactly one immutable artifact."""
    try:
        requirement = requirement_line(entry)
    except ValueError:
        return False
    specifiers = list(requirement.specifier)
    if len(specifiers) != 1:
        return False
    only = specifiers[0]
    # `==1.2.*` pins a range, not a release; `===` compares strings, not versions
    return only.operator == "==" and not only.version.endswith(".*")


def unpinned(entries: list[str]) -> list[str]:
    """The subset that is not pinned, in input order."""
    return [entry for entry in entries if not is_pinned(entry)]


def assert_all_pinned(entries: list[str]) -> None:
    """Raise `ValueError` naming every offending entry and the required form.

    An entry that is not a requirement at all is named with the reason; it is quoted
    with `repr`, so a line break in it shows as `\\n` and never breaks the message."""
    malformed: list[str] = []
    loose: list[str] = []
    for entry in entries:
        try:
            requirement_line(entry)
        except ValueError as exc:
            malformed.append(f"{entry!r} ({exc})")
            continue
        if not is_pinned(entry):
            loose.append(repr(entry))
    if not malformed and not loose:
        return
    problems: list[str] = []
    if malformed:
        problems.append(
            f"{', '.join(malformed)} {'is' if len(malformed) == 1 else 'are'} "
            "not a single requirement"
        )
    if loose:
        problems.append(
            f"{', '.join(loose)} {'is' if len(loose) == 1 else 'are'} not pinned"
        )
    raise ValueError(
        "every requirement must name one immutable artifact, so a rebuild "
        f"installs the same thing: {'; '.join(problems)} — {REQUIRED_FORM}"
    )


# ---------------------------------------------------------------------------
# Resolving ranges to pins
#
# Used where the platform derives requirements itself rather than a caller typing
# them — today that is harness→runtime conversion, which reads the source
# Harness's own `pyproject.toml` dependencies (ranges like `strands-agents >=
# 1.15.0`). Refusing those would block conversion outright, and exempting them
# would leave a spec that resolves differently on every rebuild; resolving them is
# the option that keeps the feature and the guarantee.
# ---------------------------------------------------------------------------

# The target the deploy pipeline installs for is the same single definition
# `zip_runtime.build_zip` resolves against: `_TARGET_PYTHON` / `_uv_platform`
# from app/core/runtime_target.py, imported above.

_NAME_EXTRAS_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[(?P<extras>[^\]]+)\])?"
)


def _canonical(name: str) -> str:
    """PEP 503 normalisation, so `Strands_Agents` matches `strands-agents`."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _strip_marker(entry: str) -> str:
    """Drop an environment marker — it constrains *when* a requirement applies,
    never *which version*."""
    return entry.split(";", 1)[0].strip()


def _split_name_extras(entry: str) -> tuple[str, str | None]:
    match = _NAME_EXTRAS_RE.match(_strip_marker(entry))
    if not match:
        return "", None
    return match.group("name"), match.group("extras")


def resolve_pins(
    entries: list[str],
    platform: list[str],
    runner: Callable[..., Any] = subprocess.run,
) -> list[str]:
    """Resolve each entry to `name[extras]==version`, preserving input order.

    Already-pinned entries pass through untouched; an entry that is not a requirement
    (a direct URL, a VCS reference) is refused. The rest go
    through `uv pip compile`, resolved for the deploy target rather than this host.

    `platform` is every requirement the deploy will install alongside `entries`
    (`zip_runtime.platform_requirements(...)`), and it goes into the compile input
    with `entries`. Without it, each entry resolves to the newest release
    satisfying *that entry alone*, and the package stage — which compiles the two
    together into a hashed lockfile — can then find the result unsatisfiable, so
    the agent never produces an artifact at all. Measured instance: `mcp>=1.19.0`
    alone resolves to `mcp==2.0.0`, but every published `strands-agents` caps
    `mcp<2.0.0`, so the lock fails.

    There is deliberately **no `--no-deps`**, and no default for `platform`:

    * The caps that matter are usually transitive (nothing names `mcp` directly;
      `strands-agents` does), so the dependency walk is what makes them visible.
      Passing `platform` as `--constraint` while keeping `--no-deps` was measured
      and does *not* work — constraints only bound projects that appear in the
      resolve, and `--no-deps` never pulls in the edges that carry the cap.
    * A defaulted `platform` would let a new call site silently reintroduce the
      isolated resolve. Callers with genuinely no platform contribution pass `[]`.

    The return value stays limited to `entries`: the compile output carries the
    whole transitive closure, but only the callers' own names are read out of it
    (the closure belongs in the build's lockfile, not in a spec). The compile also
    **drops extras** from its output (`botocore[crt]` resolves to `botocore==…`),
    which would silently change what gets installed, so extras are re-attached here
    from the input.
    """
    loose = [entry for entry in entries if not is_pinned(entry) and _strip_marker(entry)]
    if not loose:
        return list(entries)

    with tempfile.TemporaryDirectory(prefix="pin-resolve-") as tmp:
        src = Path(tmp) / "requirements.in"
        out = Path(tmp) / "resolved.txt"
        src.write_text(requirements_file_text([*platform, *loose]), encoding="utf-8")
        proc = runner(
            [
                "uv", "pip", "compile", str(src), "--quiet",
                "--python-version", _TARGET_PYTHON,
                "--python-platform", _uv_platform(),
                # Keep conversion-time pins inside the same wheel-only artifact
                # set the package stage can install for AgentCore Runtime.
                "--only-binary=:all:",
                "-o", str(out),
            ],
            capture_output=True,
            text=True,
            env=build_env(),
        )
        if proc.returncode != 0:
            detail = clip_tail((proc.stderr or proc.stdout or "").strip(), 1000)
            raise ValueError(
                "could not resolve requirements to pinned versions — the input "
                "includes the platform's own requirement lists, so the conflict "
                f"may be between those and the requested entries: {detail}"
            )
        resolved_text = out.read_text(encoding="utf-8")

    # name -> "name==version", from the compile output
    pinned_by_name: dict[str, str] = {}
    for line in resolved_text.splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped or "==" not in stripped:
            continue
        name, _, _ = stripped.partition("==")
        pinned_by_name[_canonical(name.strip())] = stripped

    out_entries: list[str] = []
    for entry in entries:
        if is_pinned(entry) or not _strip_marker(entry):
            out_entries.append(entry)
            continue
        name, extras = _split_name_extras(entry)
        pin = pinned_by_name.get(_canonical(name))
        if pin is None:
            raise ValueError(
                f"requirement {entry!r} was not present in the resolver output — "
                "cannot pin it"
            )
        if extras:
            pinned_name, _, version = pin.partition("==")
            pin = f"{pinned_name}[{extras}]=={version}"
        out_entries.append(pin)
    return out_entries
