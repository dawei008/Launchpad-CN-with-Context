#!/usr/bin/env python3
"""China-region correctness check: shipped code must not call AgentCore APIs that do not
exist in the ``aws-cn`` partition.

The AgentCore Evaluations / Optimizations / Datasets / ABTests / ConfigurationBundles /
Gateway-rule control-plane APIs are absent in ``cn-northwest-1``; evaluation and
optimization here run on the platform's own engine instead. A call to one of them fails
only at run time, in the region, so the names are refused at the gate.

Scope: ``backend/app``, ``backend/lambdas``, ``infra`` and ``scripts`` — every file git
tracks there plus untracked files that are not ignored, so a new file is scanned before
it is committed. ``create_dataset`` is matched only in its client-call shape
(``<client>.create_dataset(``): the FastAPI handler ``def create_dataset(`` is ours.

A scan that reads no file is a FAILURE, not a pass: outside a git checkout (or with a
wrong root) ``git ls-files`` lists nothing, and a gate that reports OK over zero files
checks nothing.

Usage: ``python3 scripts/cn_forbidden_api_check.py [--root DIR]``. Exit 0 = clean,
1 = hits or nothing scanned.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

SCOPES: tuple[str, ...] = ("backend/app", "backend/lambdas", "infra", "scripts")
# This file spells the names it forbids.
EXCLUDED: frozenset[str] = frozenset({"scripts/cn_forbidden_api_check.py"})

FORBIDDEN = re.compile(
    r"\b(StartBatchEvaluation|GetBatchEvaluation|start_batch_evaluation"
    r"|CreateEvaluator|create_evaluator|CreateDataset"
    r"|CreateOnlineEvaluationConfig|create_online_evaluation_config"
    r"|StartRecommendation|start_recommendation"
    r"|CreateConfigurationBundle|create_configuration_bundle"
    r"|CreateABTest|create_ab_test|GatewayRule|agentcore_eval)\b"
    r"|\.create_dataset\("
)


def scoped_files(root: Path) -> list[str]:
    """Tracked + untracked-not-ignored files under ``SCOPES``, relative to ``root``.
    Empty when ``root`` is not inside a git work tree."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard",
             "--", *SCOPES],
            cwd=root, capture_output=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    names = {name for name in out.decode("utf-8", "replace").split("\0") if name}
    return sorted(name for name in names - EXCLUDED if (root / name).is_file())


def scan(root: Path) -> tuple[int, list[str]]:
    """``(files scanned, ["path:line: text", …])``."""
    files = scoped_files(root)
    hits: list[str] = []
    for name in files:
        try:
            text = (root / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # binary or unreadable: nothing callable to find
        for number, line in enumerate(text.splitlines(), start=1):
            if FORBIDDEN.search(line):
                hits.append(f"{name}:{number}: {line.strip()}")
    return len(files), hits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    scanned, hits = scan(args.root)
    if scanned == 0:
        print(f"cn_forbidden_api: FAIL — 0 files scanned under {args.root} "
              f"({', '.join(SCOPES)}); is this a git checkout?")
        return 1
    if hits:
        print("\n".join(hits))
        print(f"cn_forbidden_api: FAIL — {len(hits)} call(s) to AgentCore APIs absent in "
              f"aws-cn ({scanned} files scanned)")
        return 1
    print(f"cn_forbidden_api: OK ({scanned} files scanned)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
