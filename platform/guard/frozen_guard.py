#!/usr/bin/env python3
"""The names no tool of this repository acts on, and the shape of a name that may be deployed.

Environments of one account and one region are told apart by name only. So every tool
that creates, changes or deletes something asks this module first and has no way around
the answer. A name it refuses is "frozen".

Two lists are read:

- the repository's (``frozen-environments.json``, next to this file): the names a default
  deployment of the two products uses. A COA deployed with upstream's default prefix, a
  Launchpad deployed without an environment suffix. With them frozen, an environment
  deployed from here can share an account with a default deployment and never touch it.
- the operator's own, outside the repository: other environments of their account that the
  tools must leave alone. It is the file the variable ``LPCOA_FROZEN_ENVIRONMENTS`` names,
  or ``~/.lpcoa/frozen-environments.json`` when that file exists; ``frozen-environments.example.json``
  shows its form. Every section of it is optional; what it holds is added to the repository's list.

How to read it (this directory is ``platform/guard``; ``platform`` is also a module of
the standard library, so it is loaded by path, never imported by name):

    spec = importlib.util.spec_from_file_location("frozen_guard", <repo>/platform/guard/frozen_guard.py)
    frozen_guard = importlib.util.module_from_spec(spec); spec.loader.exec_module(frozen_guard)
    frozen = frozen_guard.load()            # raises OSError / ValueError: refuse, never assume "nothing frozen"

Standard library only. The operator's list is on the operator's machine. A reader that runs
elsewhere knows the repository's list alone: the CDK app, a build host, a console host (which
checks out one product's subdirectory and keeps a literal copy that a test compares with
``load(operator=None)``).

The rules:

- COA resource prefix: frozen when it is one of ``coa.prefixes`` or starts with one
  followed by ``-`` or ``_`` (``coa``, ``coa-v3``, ``coa_dev``), whatever the environment
  name and whatever the case. ``coa3`` is not frozen.
- COA names derived from a frozen prefix are frozen: a stack ``<prefix>-...``, a runtime
  ``<prefix>_...``, an SSM path ``/<prefix>/...``.
- Launchpad: the environment names of ``launchpad.env_names`` (the empty one included),
  the stacks of ``launchpad.stack_names``, the gateways of ``launchpad.gateway_names``
  (a gateway id is its name plus a 10-character suffix), and the gateway role
  ``<launchpad.gateway_role_base>-<region>`` without an environment suffix.
- Other names (``names``) and pieces of text (``substrings``), in the operator's list only:
  a resource or a repository of theirs that fits none of the shapes above. The tool that reads
  a file of values refuses a value that holds one.
- Hashed values (``hashed.sha256``), in the operator's list: an identifier that must be
  recognised and must not be written down. ``value_frozen`` hashes what it is given and
  compares; nothing here can turn a digest back into the value.

A deployable COA name has one shape in every tool (``COA_PREFIX``, ``COA_ENV``): a
lower-case letter followed by lower-case letters and digits. With no ``-`` or ``_`` in
either, ``<prefix>-<env>-<name>`` and ``<prefix>_<env>_<name>`` split one way only.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

DATA = Path(__file__).with_name("frozen-environments.json")
#: The variable that names the operator's own list.
OPERATOR_VARIABLE = "LPCOA_FROZEN_ENVIRONMENTS"

#: A COA resource prefix: 2 to 16 characters.
COA_PREFIX = re.compile(r"[a-z][a-z0-9]{1,15}")
#: A COA environment name: 1 to 16 characters.
COA_ENV = re.compile(r"[a-z][a-z0-9]{0,15}")
COA_PREFIX_RULE = "a lower-case letter, then lower-case letters and digits, 2 to 16 characters"
COA_ENV_RULE = "a lower-case letter, then lower-case letters and digits, 1 to 16 characters"

_GATEWAY_ID_SUFFIX = re.compile(r"-[a-z0-9]{10}")
_REGION = re.compile(r"[a-z]{2}(-[a-z]+)+-\d")
_SHA256 = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Frozen:
    """The list, as read. Every name is lower-case."""

    coa_prefixes: frozenset[str]
    launchpad_env_names: frozenset[str]
    launchpad_stack_names: frozenset[str]
    launchpad_gateway_names: frozenset[str]
    launchpad_gateway_role_base: str
    #: sha256 digests (lower-case hex) of identifiers that are not written down anywhere.
    value_sha256: frozenset[str] = frozenset()
    #: Other names and pieces of text of the operator's list.
    names: frozenset[str] = frozenset()
    substrings: frozenset[str] = frozenset()
    #: The operator's list that was read, or None when there is none.
    operator_file: str | None = None


def _names(section: object, key: str, *, allow_empty_name: bool = False) -> frozenset[str]:
    values = section.get(key) if isinstance(section, dict) else None
    if not isinstance(values, list) or not values:
        raise ValueError(f"{key} is missing or empty")
    for value in values:
        if not isinstance(value, str) or (not value and not allow_empty_name) or value != value.strip():
            raise ValueError(f"{key} holds something that is not a name: {value!r}")
    return frozenset(value.lower() for value in values)


def _digests(section: object) -> frozenset[str]:
    """``hashed.sha256``. No ``hashed`` section: no hashed values. A section that is there must be well formed."""
    if section is None:
        return frozenset()
    values = section.get("sha256") if isinstance(section, dict) else None
    if not isinstance(values, list) or not values:
        raise ValueError("hashed.sha256 is missing or empty")
    for value in values:
        if not isinstance(value, str) or not _SHA256.fullmatch(value):
            raise ValueError("hashed.sha256 holds something that is not a sha256 digest (64 lower-case hex digits)")
    return frozenset(values)


def operator_list() -> Path | None:
    """Where the operator's own list is, or None when they have none.

    The file ``LPCOA_FROZEN_ENVIRONMENTS`` names (it is read even when it is not there, so a
    mistyped path is an error); without the variable, ``~/.lpcoa/frozen-environments.json`` when that file exists.
    """
    named = os.environ.get(OPERATOR_VARIABLE)
    if named:
        return Path(named)
    default = Path.home() / ".lpcoa" / "frozen-environments.json"
    return default if default.is_file() else None


_ASK = object()
_OPERATOR_SECTIONS = {
    "coa": ("prefixes",),
    "launchpad": ("env_names", "stack_names", "gateway_names"),
    "hashed": ("sha256",),
}


def _object(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        raise ValueError(f"{path.name} is not JSON ({error})") from error
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} is not a JSON object")
    return data


def _additions(path: Path) -> dict[str, frozenset[str]]:
    """The operator's list: every section optional, nothing in it that this module would not understand."""
    data = _object(path)
    try:
        for key, value in data.items():
            if key == "//":
                continue
            if key in ("names", "substrings"):
                continue
            if key not in _OPERATOR_SECTIONS or not isinstance(value, dict):
                raise ValueError(f"{key!r} is not a section of an operator's list")
            for inner in value:
                if inner not in _OPERATOR_SECTIONS[key]:
                    raise ValueError(f"{key}.{inner} is not a key of an operator's list")

        def names(section: str, key: str) -> frozenset[str]:
            holder = data.get(section, {}) if section else data
            return _names(holder, key) if key in holder and holder[key] != [] else frozenset()

        return {
            "coa_prefixes": names("coa", "prefixes"),
            "launchpad_env_names": names("launchpad", "env_names"),
            "launchpad_stack_names": names("launchpad", "stack_names"),
            "launchpad_gateway_names": names("launchpad", "gateway_names"),
            "names": names("", "names"),
            "substrings": names("", "substrings"),
            "value_sha256": _digests(data.get("hashed")),
        }
    except ValueError as error:
        raise ValueError(f"{path.name}: {error}") from error


def load(path: Path = DATA, *, operator: object = _ASK) -> Frozen:
    """The repository's list with the operator's own added to it.

    ``operator``: the operator's list; by default the one ``operator_list()`` finds; ``None`` for the
    repository's list alone. Raises ``OSError`` or ``ValueError`` on a list that cannot be trusted:
    unreadable, malformed, or (the repository's) empty.
    """
    data = _object(path)
    try:
        coa, launchpad = data.get("coa"), data.get("launchpad")
        base = launchpad.get("gateway_role_base") if isinstance(launchpad, dict) else None
        if not isinstance(base, str) or not base:
            raise ValueError("gateway_role_base is missing or empty")
        frozen = Frozen(
            coa_prefixes=_names(coa, "prefixes"),
            launchpad_env_names=_names(launchpad, "env_names", allow_empty_name=True),
            launchpad_stack_names=_names(launchpad, "stack_names"),
            launchpad_gateway_names=_names(launchpad, "gateway_names"),
            launchpad_gateway_role_base=base.lower(),
            value_sha256=_digests(data.get("hashed")),
        )
    except ValueError as error:
        raise ValueError(f"{path.name}: {error}") from error
    own = operator_list() if operator is _ASK else operator
    if own is None:
        return frozen
    added = _additions(Path(own))
    return Frozen(
        coa_prefixes=frozen.coa_prefixes | added["coa_prefixes"],
        launchpad_env_names=frozen.launchpad_env_names | added["launchpad_env_names"],
        launchpad_stack_names=frozen.launchpad_stack_names | added["launchpad_stack_names"],
        launchpad_gateway_names=frozen.launchpad_gateway_names | added["launchpad_gateway_names"],
        launchpad_gateway_role_base=frozen.launchpad_gateway_role_base,
        value_sha256=frozen.value_sha256 | added["value_sha256"],
        names=added["names"],
        substrings=added["substrings"],
        operator_file=str(own),
    )


def coa_prefix_frozen(prefix: str, frozen: Frozen) -> bool:
    """Whether ``prefix`` is a frozen COA prefix or of its family (``<prefix>-...``, ``<prefix>_...``)."""
    text = prefix.lower()
    return any(text == one or text.startswith((f"{one}-", f"{one}_")) for one in frozen.coa_prefixes)


def coa_stack_frozen(name: str, frozen: Frozen) -> bool:
    """Whether the CloudFormation stack ``name`` is one of a frozen COA prefix (``<prefix>-...``)."""
    text = name.lower()
    return any(text.startswith(f"{one}-") for one in frozen.coa_prefixes)


def coa_runtime_name_frozen(name: str, frozen: Frozen) -> bool:
    """Whether the AgentCore runtime ``name`` is one of a frozen COA prefix (``<prefix>_...``)."""
    text = name.lower()
    return any(text.startswith(f"{one}_") for one in frozen.coa_prefixes)


def coa_ssm_path_frozen(path: str, frozen: Frozen) -> bool:
    """Whether the SSM parameter ``path`` is under a frozen COA prefix (``/<prefix>/...``)."""
    text = path.lower()
    return any(text == f"/{one}" or text.startswith(f"/{one}/") for one in frozen.coa_prefixes)


def launchpad_env_frozen(env_name: str, frozen: Frozen) -> bool:
    """Whether ``env_name`` is a frozen Launchpad environment. The empty name is the default one."""
    return env_name.lower() in frozen.launchpad_env_names


def launchpad_stack_frozen(name: str, frozen: Frozen) -> bool:
    """Whether the stack ``name`` is one of a Launchpad without an environment suffix, or one the operator listed."""
    return name.lower() in frozen.launchpad_stack_names


def launchpad_gateway_frozen(name_or_id: str, frozen: Frozen) -> bool:
    """Whether a gateway name, or a gateway id (name plus a 10-character suffix), is a frozen gateway's."""
    text = name_or_id.lower()
    if text in frozen.launchpad_gateway_names:
        return True
    return any(
        text.startswith(f"{one}-") and _GATEWAY_ID_SUFFIX.fullmatch(text[len(one) :])
        for one in frozen.launchpad_gateway_names
    )


def launchpad_gateway_role_frozen(role_name: str, frozen: Frozen) -> bool:
    """Whether ``role_name`` is the gateway role without an environment suffix: ``<base>-<region>``."""
    text = role_name.lower()
    base = f"{frozen.launchpad_gateway_role_base}-"
    return text.startswith(base) and bool(_REGION.fullmatch(text[len(base) :]))


def value_frozen(value: str, frozen: Frozen) -> bool:
    """Whether ``value``, exactly as given, is one of the identifiers kept as digests only."""
    return hashlib.sha256(value.encode()).hexdigest() in frozen.value_sha256


def stack_frozen(name: str, frozen: Frozen) -> bool:
    """Whether the stack ``name`` belongs to a frozen environment of either product."""
    return coa_stack_frozen(name, frozen) or launchpad_stack_frozen(name, frozen)
