#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The teardown call destroy.sh makes to the federation provisioner function.

``request`` prints the payload; ``reply`` turns the function's answer into one
tab-separated line per finding for the shell to read:

    gone <name>
    left <name> <what still exists> <reason>      (also "refused": nothing was touched)
    native-revoked <database>
    native-left <database> <reason>
    note <text>
    outdated <what the function answered>         (a creator function without the teardown call)
    failed <what the function answered>

A name the answer does not mention counts as left: only "gone" says gone.
"""

from __future__ import annotations

import argparse
import json
import sys

ACTION = "teardown_federated"


def request(names: list[str], native_grants: bool) -> str:
    return json.dumps({"action": ACTION, "names": names, "nativeGrants": native_grants})


def _line(*fields: str) -> str:
    return "\t".join(" ".join(str(field).split()) or "-" for field in fields)


def reply(text: str, names: list[str]) -> list[str]:
    try:
        answer = json.loads(text)
    except ValueError:
        answer = None
    teardown = answer.get("teardown") if isinstance(answer, dict) else None
    if not isinstance(teardown, dict) or not isinstance(teardown.get("federated"), list):
        error = answer if isinstance(answer, dict) else {}
        said = " ".join(str(error[key]) for key in ("errorType", "errorMessage") if error.get(key))
        # Without the call, the handler reads the payload as a scan pipeline's state and misses its first key.
        outdated = error.get("errorType") == "KeyError" and "datasourceId" in str(error.get("errorMessage"))
        return [_line("outdated" if outdated else "failed", "-", "-", said or text[:300] or "an empty answer")]

    lines = []
    answered = {}
    for entry in teardown["federated"]:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            answered[entry["name"]] = entry
    for name in names:
        entry = answered.get(name)
        if entry is None:
            lines.append(_line("left", name, "unknown", "the function's answer does not mention it"))
        elif entry.get("outcome") == "gone" and not entry.get("left"):
            lines.append(_line("gone", name))
        else:
            what = ", ".join(entry.get("left") or []) or "untouched"
            reason = entry.get("reason") or "no reason given"
            if entry.get("outcome") == "refused":
                reason = f"refused: {reason}"
            lines.append(_line("left", name, what, reason))

    grants = teardown.get("nativeGrants")
    if isinstance(grants, dict):
        for database in grants.get("revoked") or []:
            lines.append(_line("native-revoked", database))
        for database in grants.get("left") or []:
            lines.append(_line("native-left", database, "-", grants.get("reason") or "no reason given"))
        if not grants.get("left") and not grants.get("principal") and grants.get("reason"):
            lines.append(_line("note", "-", "-", grants["reason"]))
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The teardown call destroy.sh makes to the federation provisioner.")
    commands = parser.add_subparsers(dest="command", required=True)
    ask = commands.add_parser("request")
    ask.add_argument("--native-grants", action="store_true")
    ask.add_argument("names", nargs="*")
    read = commands.add_parser("reply")
    read.add_argument("file")
    read.add_argument("names", nargs="*")
    args = parser.parse_args(argv)
    if args.command == "request":
        print(request(args.names, args.native_grants))
        return 0
    with open(args.file, encoding="utf-8") as handle:
        print("\n".join(reply(handle.read(), args.names)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
