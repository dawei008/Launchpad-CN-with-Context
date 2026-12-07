#!/usr/bin/env python3
# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0
"""Fail when an image's Dockerfile fetches from a place no build argument can redirect.

A build host inside China cannot reach pypi.org, download.pytorch.org, github.com or
docker.io at a usable speed. The image Dockerfiles therefore take every package source
as a build argument whose default is the public source
(``infra/lib/utils/image-build-sources.ts``, ``docs/cn/interfaces/dev-setup.md`` §6.3).
This check keeps a later edit from adding a download that bypasses those arguments:

    scripts/cn_dockerfile_sources.py                 # the Dockerfiles in IMAGE_DOCKERFILES
    scripts/cn_dockerfile_sources.py <Dockerfile>... # these files

Reported, outside comments and ``ARG`` lines:

  - a fixed ``http(s)://`` address (not ``localhost``, ``127.0.0.1`` or ``${...}``);
  - a package index named on a command line (``--index-url``, ``--extra-index-url``,
    ``--find-links``, ``-i``, ``-f``) that is not a ``${...}`` argument;
  - a base image or ``COPY --from=`` image that is neither a stage of the file, a
    ``${...}`` argument, ``scratch``, nor from public.ecr.aws;
  - a command that fetches by itself (``spacy download``, ``nltk.download``, ``git clone``,
    ``git+``, ``npm install``/``ci``, ``go install``, ``uv sync``, ``from_pretrained``,
    ``playwright install``, ``huggingface``), beyond the occurrences listed in
    ``ALLOWED_IMPLICIT`` (each of those has a build argument that replaces it).

Not recognised: an address without a scheme (``wget example.com/x``) or built from a
variable (``curl "https://${HOST}/x"``, ``ARG X=https://…`` then ``curl $X``), a download
made by a script the Dockerfile runs, an operating-system package step (``dnf``, ``yum``),
or a fetching command that is not on the list.

Exit status: 0 nothing found; 1 a problem is listed on stderr; 2 usage error.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# The images the CDK app builds, relative to the repository root.
IMAGE_DOCKERFILES = (
    "packages/context-manager/Dockerfile",
    "packages/ontology-engine/Dockerfile",
    "packages/sources/database/enrichment/Dockerfile",
    "packages/sources/documents/kg-build/Dockerfile",
    "packages/sources/documents/preprocessing/Dockerfile",
    "packages/vkg/Dockerfile",
    "entry/Dockerfile",
    "idp/keycloak/Dockerfile",
    "idp/jwks-proxy/Dockerfile",
)

IMPLICIT_FETCHES = (
    "spacy download",
    "nltk.download",
    "git clone",
    "git+",
    "npm install",
    "npm ci",
    "go install",
    "huggingface",
    "from_pretrained",
    "playwright install",
    "uv sync",
)
# Occurrences a build argument replaces: SPACY_MODEL_URL, when set, is installed
# instead of running `spacy download`.
ALLOWED_IMPLICIT = {"packages/sources/documents/preprocessing/Dockerfile": {"spacy download": 1}}
REACHABLE_REGISTRY = "public.ecr.aws/"


def problems_in(text: str, allowed_implicit: dict[str, int] | None = None) -> list[str]:
    """What a Dockerfile's text would still fetch from outside its build arguments."""
    lines = text.split("\n")
    found: list[str] = []
    for number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if stripped.startswith("#") or stripped.startswith("ARG "):
            continue
        for url in re.findall(r"https?://[^\s\"'\\)]+", line):
            host = url.split("//", 1)[1]
            if host.startswith(("localhost", "127.0.0.1", "${")):
                continue
            found.append(f"line {number}: {url} is fetched from a fixed address")
        if re.search(r"(?:--index-url|--extra-index-url|--find-links|\s-i|\s-f)[ =](?!\$\{)\S*://", line):
            found.append(f"line {number}: a package index is named on the command line")
    stages = set(re.findall(r"^FROM\s+.*\sAS\s+(\S+)\s*$", text, flags=re.MULTILINE | re.IGNORECASE))
    for number, line in enumerate(lines, start=1):
        images = []
        match = re.match(r"\s*FROM\s+(?:--\S+\s+)*(\S+)", line, flags=re.IGNORECASE)
        if match:
            images.append(match.group(1))
        images += re.findall(r"--from=(\S+)", line)
        for image in images:
            if image in stages or image.isdigit() or image == "scratch" or image.startswith("${"):
                continue
            if not image.startswith(REACHABLE_REGISTRY):
                found.append(f"line {number}: the image {image} is not from {REACHABLE_REGISTRY}")
    for command in IMPLICIT_FETCHES:
        allowed = (allowed_implicit or {}).get(command, 0)
        count = sum(line.count(command) for line in lines if not line.strip().startswith("#"))
        if count != allowed:
            found.append(f"`{command}` occurs {count} time(s), {allowed} of them behind a build argument")
    return found


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if any(argument.startswith("-") for argument in arguments):
        print(__doc__, file=sys.stderr)
        return 2
    targets = arguments or [str(REPO_ROOT / name) for name in IMAGE_DOCKERFILES]
    failed = False
    for target in targets:
        path = Path(target)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as error:
            print(f"cn-dockerfile-sources: {error}", file=sys.stderr)
            return 1
        try:
            name = path.resolve().relative_to(REPO_ROOT).as_posix()
        except ValueError:
            name = target
        found = problems_in(text, ALLOWED_IMPLICIT.get(name))
        if found:
            failed = True
            print(
                f"cn-dockerfile-sources: {name} would fetch from outside its build arguments; "
                "take the source as an ARG that defaults to the public one "
                "(infra/lib/utils/image-build-sources.ts):\n  " + "\n  ".join(found),
                file=sys.stderr,
            )
    if failed:
        return 1
    print(f"cn-dockerfile-sources: OK ({len(targets)} Dockerfile(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
