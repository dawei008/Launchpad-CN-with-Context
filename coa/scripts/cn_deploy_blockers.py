#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
"""List the deploy blockers of synthesized stacks, and fail when there is one.

A stack whose wiring is knowingly incomplete, or that was synthesized with stand-in
values, carries a deploy blocker: a rule named ``DeployBlocker<Id>`` in the template's
``Rules`` section whose assertion no parameter value can satisfy
(``SCLStack.blockDeployment`` in ``infra/lib/constructs/scl-stack.ts``). CloudFormation
refuses to create or update such a stack by itself, when a change set is executed or on
a direct create or update, before any resource is created; a change set for it can
still be created. This script reads the same rules
from a ``cdk synth`` output directory so that a deploy script can refuse first, with
the reasons, before anything is built or pushed.

    scripts/cn_deploy_blockers.py <cdk.out> [<stack name> ...]

Without stack names every stack of the directory is checked; with names, only those
(a deployment phase). Exit status: 0 no blocker in the checked stacks; 1 at least one
(each printed as ``<stack>: <reason>`` on standard error); 2 the directory has no
template, a named stack is not in it, or the manifest or a template cannot be read
(a stack the manifest lists without its template included).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

BLOCKER_PREFIX = "DeployBlocker"
_TEMPLATE_SUFFIX = ".template.json"


def blockers_of(template: dict[str, Any]) -> dict[str, str]:
    """Blocker id -> reason, for one template. Empty when the stack can be deployed."""
    found: dict[str, str] = {}
    rules = template.get("Rules") or {}
    for logical_id, rule in rules.items():
        if not logical_id.startswith(BLOCKER_PREFIX):
            continue
        assertions = (rule or {}).get("Assertions") or [{}]
        reason = assertions[0].get("AssertDescription") or "no reason given"
        found[logical_id[len(BLOCKER_PREFIX) :]] = str(reason)
    return found


class SynthOutputError(Exception):
    """The synth output cannot be trusted to list every stack with its template."""


def stack_templates(directory: Path) -> dict[str, Path]:
    """Stack name -> template file, for every stack of a synth output.

    The stacks are those of the cloud assembly manifest. CDK does not clean its
    output directory, so a template left by an earlier synth of another
    configuration is not a stack of this one. Without a manifest (a directory of
    templates only) every ``*.template.json`` counts.
    """
    found = {file.name[: -len(_TEMPLATE_SUFFIX)]: file for file in sorted(directory.glob(f"*{_TEMPLATE_SUFFIX}"))}
    manifest = directory / "manifest.json"
    if not manifest.is_file():
        return found
    try:
        artifacts = json.loads(manifest.read_text(encoding="utf-8")).get("artifacts") or {}
    except (OSError, ValueError, AttributeError) as error:
        raise SynthOutputError(f"cannot read {manifest}: {error}") from error
    current: dict[str, Path] = {}
    for name, artifact in artifacts.items():
        if (artifact or {}).get("type") != "aws:cloudformation:stack":
            continue
        template = directory / str(
            (artifact.get("properties") or {}).get("templateFile") or f"{name}{_TEMPLATE_SUFFIX}"
        )
        if not template.is_file():
            # A stack the manifest lists must not be passed over as "no blocker".
            raise SynthOutputError(f"{manifest} lists the stack {name}, but its template {template.name} is missing")
        current[name] = template
    return current


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if not arguments or arguments[0] in ("-h", "--help"):
        print(__doc__, file=sys.stderr)
        return 2
    directory = Path(arguments[0])
    try:
        templates = stack_templates(directory) if directory.is_dir() else {}
    except SynthOutputError as error:
        print(f"cn-deploy-blockers: {error}", file=sys.stderr)
        return 2
    if not templates:
        print(f"cn-deploy-blockers: no *{_TEMPLATE_SUFFIX} in {directory}", file=sys.stderr)
        return 2
    selected = arguments[1:] or list(templates)
    unknown = [name for name in selected if name not in templates]
    if unknown:
        print(
            f"cn-deploy-blockers: not in {directory}: {', '.join(unknown)} (stacks there: {', '.join(templates)})",
            file=sys.stderr,
        )
        return 2

    count = 0
    blocked_stacks = 0
    for name in selected:
        try:
            found = blockers_of(json.loads(templates[name].read_text(encoding="utf-8")))
        except (OSError, ValueError, AttributeError) as error:
            print(f"cn-deploy-blockers: cannot read the template of {name}: {error}", file=sys.stderr)
            return 2
        if found:
            blocked_stacks += 1
        for reason in found.values():
            count += 1
            print(f"{name}: {reason}", file=sys.stderr)
    if count:
        print(
            f"cn-deploy-blockers: {count} deploy blocker(s) in {blocked_stacks} of {len(selected)} stack(s)",
            file=sys.stderr,
        )
        return 1
    print(f"cn-deploy-blockers: no deploy blocker in {len(selected)} stack(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
