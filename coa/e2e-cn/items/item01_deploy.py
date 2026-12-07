#!/usr/bin/env python3
"""Acceptance item 1 — deployment: every stack of the deployment is complete, and a
second deployment brings no change (or only the expected ones).

Read-only: lists CloudFormation stacks and their latest events. The second-deployment
check uses what the operator supplies: either --diff-log (output of `cdk diff` taken
after the first deployment — no stack name, and no `--all`, which is not an option of
diff) or --second-deploy-log (output of the second `cdk deploy`). Without one of them
that part is reported as not-run.

The stacks of the deployment are those named `<prefix>-<env>-*`, except the acceptance run's
own test data (`<prefix>-<env>-e2e-jdbc`, tools/fixtures.py): the CDK app does not know that
stack, so no diff covers it. It is listed in the result under its own heading.

  python3 items/item01_deploy.py --profile <P> --region cn-northwest-1 --prefix PFX --env ENV \
      [--expect-stacks 16] [--diff-log diff.txt | --second-deploy-log deploy2.txt] \
      [--expected-change '<stack regex>' | '<stack regex>=<resource regex>' ...]

--expected-change names what may differ: a whole stack, or (with `=`) only the resources of a
stack whose line in the diff log (path and logical id) matches the second regex. With
--second-deploy-log, which names no resources, only the first form covers a stack.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import cmd, fixtures  # noqa: E402
from lib.evidence import ACCEPTANCE_ITEMS, Item, Masker, refresh_summary  # noqa: E402
from lib.judge import parse_diff_log, second_deployment  # noqa: E402

GOOD = {"CREATE_COMPLETE", "UPDATE_COMPLETE"}


def main(argv: list[str] | None = None) -> int:
    p = cmd.base_parser(__doc__.split("\n")[0])
    p.add_argument("--expect-stacks", type=int, default=0, help="minimum number of stacks expected (0 = do not check)")
    p.add_argument("--diff-log")
    p.add_argument("--second-deploy-log")
    p.add_argument(
        "--expected-change",
        action="append",
        default=[],
        help="'<stack regex>': the stack may differ; '<stack regex>=<resource regex>': only those resources of it may",
    )
    args = p.parse_args(argv)
    cfg = cmd.cfg_for(args, f"cloudformation {args.region} {args.prefix}-{args.env}-*")
    cf = cmd.session(args).client("cloudformation")
    test_data_stack = fixtures.Names(args.prefix, args.env).stack
    with Item(cfg, 1, ACCEPTANCE_ITEMS[1], Masker([])) as it:
        name_prefix = f"{args.prefix}-{args.env}-"
        stacks = []
        for page in cf.get_paginator("describe_stacks").paginate():
            for s in page["Stacks"]:
                if s["StackName"] == test_data_stack:
                    it.observe("acceptance test data stack (not a stack of the deployment)", s["StackStatus"])
                    continue
                if s["StackName"].startswith(name_prefix) and not s.get("ParentId"):
                    stacks.append(
                        {
                            "name": s["StackName"],
                            "status": s["StackStatus"],
                            "created": s["CreationTime"],
                            "updated": s.get("LastUpdatedTime"),
                            "reason": s.get("StackStatusReason", ""),
                        }
                    )
        stacks.sort(key=lambda s: s["name"])
        it.save_json("stacks.json", stacks)
        it.require("stacks found", bool(stacks), f"{len(stacks)} stacks named {name_prefix}*")
        if args.expect_stacks:
            it.check(
                "number of stacks",
                len(stacks) >= args.expect_stacks,
                f"{len(stacks)} found, at least {args.expect_stacks} expected",
            )
        bad = [f"{s['name']}={s['status']}" for s in stacks if s["status"] not in GOOD]
        it.check("every stack CREATE_COMPLETE or UPDATE_COMPLETE", not bad, bad or f"{len(stacks)} stacks")
        it.observe(
            "stacks in UPDATE_COMPLETE (updated after creation)",
            [s["name"] for s in stacks if s["status"] == "UPDATE_COMPLETE"],
        )

        allowed = args.expected_change
        if args.diff_log:
            text = Path(args.diff_log).read_text(errors="replace")
            it.save_text("second-deploy-diff.txt", text)
            diff = parse_diff_log(text)
            for name, ok, detail in second_deployment(diff, [s_["name"] for s_ in stacks], allowed):
                it.check(name, ok, detail)
            # `cdk diff` leaves out a change it takes for a non-ASCII character CloudFormation
            # stored as "?": the stack then reads "no differences". Recorded, not judged.
            it.observe("cdk diff: changes left out as likely mangled non-ASCII characters", diff["omitted"])
        elif args.second_deploy_log:
            text = Path(args.second_deploy_log).read_text(errors="replace")
            it.save_text("second-deploy.txt", text)
            done = re.findall(r"✅\s+(\S+)( \(no changes\))?", text)
            changed = sorted({n for n, nochange in done if not nochange})
            whole = [a for a in allowed if "=" not in a]  # this log names stacks, not resources
            unexpected = [c for c in changed if not any(re.search(a, c) for a in whole)]
            it.check(
                "second deployment covered every stack",
                len({n for n, _ in done}) >= len(stacks),
                f"{len(done)} stacks reported, {len(stacks)} deployed",
            )
            it.check(
                "second deployment: no unexpected change",
                not unexpected,
                {"changed": changed, "unexpected": unexpected},
            )
        else:
            it.incomplete("second deployment not checked: pass --diff-log or --second-deploy-log")
    refresh_summary(cfg)  # the summary must not predate this result
    return 0 if it.status == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
