#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
"""Which deployment a script may act on, and from which checkout it may deploy.

The deployments of one account and region are told apart by name only: the resource
prefix and the environment name. No script has a default for either. A script that
was not told both refuses to run, and so does one that was told the name of a frozen
live environment.

The frozen environments and the shape of a deployable name are the repository's one
list, ``platform/guard`` at the top of the checkout (``frozen-environments.json`` and
``frozen_guard.py``, whose docstring has the rules). This module asks it; it holds no
name of its own.

    deploy_target.py target   --tool <name> --prefix=<prefix> --env=<env>
    deploy_target.py prefix   --tool <name> --prefix=<prefix>
    deploy_target.py checkout --tool <name> --repo <dir> --expect-commit=<commit id>
    deploy_target.py frozen-stacks --tool <name>      (stack names on stdin)

``target`` is for a script that names a deployment. ``prefix`` is for one that is given
the prefix alone. A prefix is refused when it is a live one or of its family
(``coa``, ``coa-...``, ``coa_...``), whatever the environment, and otherwise when it or
the environment is not a deployable name: a lower-case letter followed by lower-case
letters and digits, the same shape the wiring tool accepts.

``checkout`` is for a script that deploys: the checkout must be at the commit being
released, with no change to a tracked file and no untracked file that git does not
ignore, so what is deployed is that commit and not what a failed ``git checkout`` left
behind. Files git ignores (``__pycache__``, ``.coverage``, ``node_modules``, build
output) are NOT seen here: a deploy itself produces them. The ones that would change an
image or a Lambda asset are caught after the synth, in the staged build contexts, by
``scripts/cn_image_context_check.py`` (``coa_check_image_contexts`` in ``image-inputs.sh``).

``frozen-stacks`` is for a script that acts on something the deployments of the account
share: it prints those of the stack names on stdin that are a frozen environment's, of
either product, so the script can refuse while such stacks exist.

Exit status: 0 go on; 2 refused, with the reason on stderr. Python callers use
``target_refusal``, ``prefix_refusal`` and ``checkout_refusal``, which return the
reason, or ``None`` when there is none.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

# <checkout>/platform/guard: this file is <checkout>/coa/scripts/lib/deploy_target.py.
GUARD_DIR = Path(__file__).resolve().parents[3] / "platform" / "guard"
FROZEN_LIST = GUARD_DIR / "frozen-environments.json"
REFUSED = 2

_COMMIT_ID = re.compile(r"[0-9a-f]{40}")
_UNREADABLE = "the list of frozen environments cannot be read ({error}), so no deployment can be told from them"


def frozen_guard() -> ModuleType:
    """The repository's guard module, loaded by path (``platform`` is a standard-library name).

    Compiled from its source here rather than imported: an import would leave a
    ``__pycache__`` in the checkout this very module is asked to find clean.
    """
    source = GUARD_DIR / "frozen_guard.py"
    module = ModuleType("frozen_guard")
    module.__file__ = str(source)
    sys.modules[module.__name__] = module  # dataclasses look their module up by name
    exec(compile(source.read_text(encoding="utf-8"), str(source), "exec"), module.__dict__)  # noqa: S102
    return module


def _prefix_problem(prefix: str, frozen_list: Path) -> str | None:
    """Why ``prefix`` cannot be a deployment's: missing, frozen, or not a deployable name."""
    if not prefix:
        return "no resource prefix was given and there is no default: name the deployment's prefix explicitly"
    try:
        guard = frozen_guard()
        frozen = guard.load(frozen_list)
    except (OSError, ValueError) as error:
        return _UNREADABLE.format(error=error)
    # The family first: 'coa-v3' is refused for what it is, not for its hyphen.
    if guard.coa_prefix_frozen(prefix, frozen):
        return (
            f"the resource prefix '{prefix}' belongs to a frozen live environment or to its family "
            f"('<prefix>', '<prefix>-...', '<prefix>_...'; {frozen_list.name}), whatever the environment name; "
            "this repository does not act on it"
        )
    # The value as given, blanks included: it is what the script goes on to build names from.
    if not guard.COA_PREFIX.fullmatch(prefix):
        return f"'{prefix}' is not a valid resource prefix ({guard.COA_PREFIX_RULE})"
    return None


def prefix_refusal(prefix: str | None, *, frozen_list: Path = FROZEN_LIST) -> str | None:
    """Why a script that is given the prefix alone must not run; ``None`` when it may."""
    return _prefix_problem(prefix or "", frozen_list)


def target_refusal(prefix: str | None, env: str | None, *, frozen_list: Path = FROZEN_LIST) -> str | None:
    """Why the deployment ``<prefix>-<env>`` must not be acted on; ``None`` when it may."""
    problem = _prefix_problem(prefix or "", frozen_list)
    if problem:
        return problem
    env = env or ""
    if not env:
        return "no environment name was given and there is no default: name the deployment's environment explicitly"
    guard = frozen_guard()
    if not guard.COA_ENV.fullmatch(env):
        return f"'{env}' is not a valid environment name ({guard.COA_ENV_RULE})"
    return None


def frozen_stacks(names: list[str], *, frozen_list: Path = FROZEN_LIST) -> list[str]:
    """Those of the CloudFormation stack ``names`` that belong to a frozen environment of either product.

    Raises ``OSError`` or ``ValueError`` when the list cannot be read.
    """
    guard = frozen_guard()
    frozen = guard.load(frozen_list)
    return [name for name in names if guard.stack_frozen(name, frozen)]


def _git(repo: Path, *args: str) -> tuple[int, str]:
    try:
        result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False)
    except OSError as error:
        return 127, str(error)
    return result.returncode, (result.stdout if result.returncode == 0 else result.stderr).strip("\n")


def checkout_refusal(repo: Path, expected_commit: str | None) -> str | None:
    """Why the checkout holding ``repo`` must not be deployed from; ``None`` when it may."""
    expected = (expected_commit or "").strip()
    if not expected:
        return (
            "no commit to deploy was given and there is no default: "
            "set SCL_EXPECT_COMMIT to the full commit id of the release"
        )
    if not _COMMIT_ID.fullmatch(expected):
        return f"'{expected}' is not a full commit id (40 lower-case hex digits); a branch or tag name can move"
    status, top = _git(repo, "rev-parse", "--show-toplevel")
    if status != 0:
        return f"{repo} is not inside a git checkout, so what would be deployed cannot be told ({top.strip()})"
    status, head = _git(Path(top), "rev-parse", "--verify", "HEAD^{commit}")
    if status != 0:
        return f"the checkout {top} has no commit checked out ({head.strip()})"
    if head.strip() != expected:
        return f"the checkout {top} is at {head.strip()}, not at the commit to deploy, {expected}"
    # Every path, in every directory of the checkout: a build context takes whatever is there.
    status, changes = _git(Path(top), "status", "--porcelain=v1", "--untracked-files=all")
    if status != 0:
        return f"the state of the checkout {top} cannot be read ({changes.strip()})"
    changed = [line for line in changes.splitlines() if line.strip()]
    if changed:
        shown = ", ".join(line[3:] for line in changed[:5]) + (", ..." if len(changed) > 5 else "")
        return (
            f"the checkout {top} is not clean: {len(changed)} path(s) changed or untracked ({shown}). "
            "Deploy from a fresh checkout of the commit"
        )
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("check", choices=("target", "prefix", "checkout", "frozen-stacks"))
    parser.add_argument("--tool", required=True, help="the calling script, named in the refusal")
    parser.add_argument("--prefix", default="")
    parser.add_argument("--env", default="")
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--expect-commit", default="")
    args = parser.parse_args(argv)
    if args.check == "frozen-stacks":
        try:
            found = frozen_stacks(sys.stdin.read().split())
        except (OSError, ValueError) as error:
            print(
                f"ERROR: {args.tool}: refusing to run: the list of frozen environments cannot be read ({error}).",
                file=sys.stderr,
            )
            return REFUSED
        if found:
            print("\n".join(found))
        return 0
    if args.check == "target":
        reason = target_refusal(args.prefix, args.env)
    elif args.check == "prefix":
        reason = prefix_refusal(args.prefix)
    else:
        if args.repo is None:
            parser.error("checkout needs --repo")
        reason = checkout_refusal(args.repo, args.expect_commit)
    if reason:
        print(f"ERROR: {args.tool}: refusing to run: {reason}.", file=sys.stderr)
        return REFUSED
    return 0


if __name__ == "__main__":
    sys.exit(main())
