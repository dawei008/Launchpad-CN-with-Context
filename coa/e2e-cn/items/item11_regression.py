#!/usr/bin/env python3
"""Acceptance item 11 — regression of the release's code. Local only, no AWS call.

The checkout that was deployed still builds what was deployed and still passes its tests:

  a. `scripts/cn-synth.sh <region> resource_prefix=PFX env=ENV query_trace_history=true`
     exits 0. The script blocks every credential source, synthesizes the whole app under the
     deployment's own names with the query trace history on (as the deployment has it), and
     proves the templates are for the region's partition.
  b. the unit tests of every project pass (`pnpm nx run-many -t test`), and
  c. the repository-level tests pass (`uv run pytest tests/unit`).

The app deploys to the China partition and nothing selects another behaviour
(docs/cn/interfaces/switches.md §2), so the synth judged here is the one for the
deployment's own region.

  python3 items/item11_regression.py --repo <checkout>/coa --prefix PFX --env ENV --region R \\
      [--gate <limiter>] [--skip-tests]

--repo is the `coa` directory of a checkout of the released commit, set up for tests
(`mise exec -- make setup`; docs/cn/interfaces/dev-setup.md). Use a checkout other than the
one a deployment is made from: tests leave files behind. --gate prefixes each heavy command
with a limiter of a shared host; without it the tests still go through the queue script when
HEAVY_RUN names one (tools/check/via-heavy-run.sh). Variables that aim a deployment (SCL_*), the run (E2E_*) or
AWS credentials are not handed to the commands.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import cmd  # noqa: E402
from lib.evidence import ACCEPTANCE_ITEMS, Item, Masker, refresh_summary  # noqa: E402

BLOCK = {
    "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_CONFIG_FILE": "/dev/null",
    "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
}
# pytest goes through the queue script of a shared host when HEAVY_RUN names one (it runs the
# command under a memory cap), and directly when it does not or when the command is already
# under a cap — as it is when --gate put it there. The projects' own test targets do the same.
VIA_HEAVY_RUN = Path(__file__).resolve().parents[3] / "tools" / "check" / "via-heavy-run.sh"

# Not handed on: credentials, and whatever would aim the synth or the tests at a deployment.
DROPPED = re.compile(r"^(AWS_|SCL_|E2E_|CDK_)")


def clean_environment(environment: dict[str, str]) -> dict[str, str]:
    """The environment the commands get: no credential source, no deployment variable."""
    env = {k: v for k, v in environment.items() if not DROPPED.match(k)}
    env.update(BLOCK)
    env["PATH"] = f"{Path.home()}/.local/bin:" + env.get("PATH", "")
    return env


def run(it: Item, name: str, argv: list[str], cwd: Path, gate: str | None, timeout: int) -> tuple[int, str]:
    full = ([gate] if gate else []) + argv
    t0 = time.time()
    try:
        r = subprocess.run(
            full, cwd=cwd, env=clean_environment(dict(os.environ)), capture_output=True, text=True, timeout=timeout
        )
        rc, out = r.returncode, r.stdout + "\n--- stderr ---\n" + r.stderr
    except subprocess.TimeoutExpired as e:
        rc, out = 124, f"timeout after {timeout}s\n{e.stdout or ''}"
    except OSError as e:  # the toolchain is not on this host
        rc, out = 127, f"{type(e).__name__}: {e}"
    it.save_text(f"{name}.log", f"$ {' '.join(full)}\n(cwd {cwd}, exit {rc}, {time.time() - t0:.0f}s)\n\n{out}")
    it.observe(f"{name}: seconds", round(time.time() - t0))
    return rc, out


def synth_command(region: str, prefix: str, env: str) -> list[str]:
    """The credentialless synth of the deployment as it is deployed: named, trace history on."""
    return [
        "mise",
        "exec",
        "--",
        "scripts/cn-synth.sh",
        region,
        f"resource_prefix={prefix}",
        f"env={env}",
        "query_trace_history=true",
    ]


def parser():
    p = cmd.base_parser(__doc__.split("\n")[0], aws=False)
    p.add_argument("--repo", required=True, help="the coa directory of a checkout set up for tests")
    p.add_argument("--prefix", required=True, help="resource prefix to synthesize under (no default on purpose)")
    p.add_argument("--env", required=True, help="environment name to synthesize under (no default on purpose)")
    p.add_argument("--region", required=True, help="the deployment's region (no default on purpose)")
    p.add_argument("--gate")
    p.add_argument("--skip-tests", action="store_true")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    repo = Path(args.repo).resolve()
    cfg = cmd.cfg_for(args, f"local checkout {repo.name}")
    with Item(cfg, 11, ACCEPTANCE_ITEMS[11], Masker([])) as it:
        head = subprocess.run(
            ["git", "-C", str(repo), "log", "-1", "--format=%H %D"], capture_output=True, text=True
        ).stdout.strip()
        it.observe("checkout", head)
        it.require("checkout has the synth script", (repo / "scripts/cn-synth.sh").is_file(), str(repo))

        rc, out = run(it, "synth", synth_command(args.region, args.prefix, args.env), repo, args.gate, 3600)
        it.check(
            f"credentialless synth for {args.region} under the deployment's names succeeds with the partition check",
            rc == 0,
            f"exit {rc}: {out.strip().splitlines()[-1] if out.strip() else ''}",
        )

        if args.skip_tests:
            it.incomplete("unit tests skipped (--skip-tests)")
        else:
            rc, out = run(
                it,
                "unit-tests",
                ["mise", "exec", "--", "pnpm", "nx", "run-many", "-t", "test", "--skip-nx-cache"],
                repo,
                args.gate,
                3 * 3600,
            )
            ok_line = re.search(r"Successfully ran target test for (\d+) projects", out)
            it.check(
                "unit tests of every project pass",
                rc == 0 and ok_line is not None,
                f"exit {rc}; {ok_line.group(0) if ok_line else 'no success line'}",
            )
            failed = re.findall(r"^\s*[-✖]\s+(\S+:test)\s*$", out, flags=re.M)
            if failed:
                it.observe("failed projects", sorted(set(failed)))
            rc2, _ = run(
                it,
                "repo-level-tests",
                [str(VIA_HEAVY_RUN), "mise", "exec", "--", "uv", "run", "pytest", "tests/unit", "-q"],
                repo,
                args.gate,
                3600,
            )
            it.check("repo-level tests (tests/unit) pass", rc2 == 0, f"exit {rc2}")
    refresh_summary(cfg)  # the summary must not predate this result
    return 0 if it.status == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
