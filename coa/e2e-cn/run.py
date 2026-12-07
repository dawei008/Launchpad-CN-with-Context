#!/usr/bin/env python3
"""Runs the twelve acceptance items against ONE deployment and writes summary.json.

  D="--prefix PFX --env ENV --region R --profile P --base-url https://<ENTRY_IP>:8443 --ca-file <ca.pem>
     --evidence-dir <dir outside the checkout> --fixtures <file written by tools/fixtures.py create>"

  python3 run.py $D --round                      # rehearsal: prints the plan, calls nothing
  python3 run.py $D --round --execute            # all twelve, in the order they depend on each other
  python3 run.py $D --run-id ID --items 6 --execute        # one item again, in the same run
  python3 run.py $D --run-id ID --teardown --execute       # delete what the run created
  python3 run.py $D --run-id ID --summary                  # summary.json from the results on disk

Without --execute nothing is called: no AWS session, no request to the entry, no browser.
The plan that is printed names every step and the calls it would make.

--prefix, --env and --region name the deployment; none has a default, and a frozen live
environment is refused before anything is read (platform/guard). The target itself is a URL
(--base-url, with the entry's own CA given as a file), and the items create and delete
namespaces and sources there, so before its first step the runner asks the target which
deployment it is (runtime-config.json: environment, region, the runtimes' names) and stops
unless it is the named one.

A round, in order: 2 sign-in, 3 namespace, [the namespace is bound to the test data],
4 scan, 5 model, 8 documents, 6 Playground, 7 MCP client, 9 permissions, 12 Chinese
namespace, 10 security, 11 regression, 1 deployment. Then the run's namespaces, sources and
user are deleted when every item passed (--teardown-after: pass | always | never).

Each item writes <evidence-dir>/<run-id>/itemNN/result.json with status pass, fail or
not-run; summary.json says ok, not_run, and for every item how long it took and where its
evidence is. RUNBOOK.md says what each item judges and what has to exist before a round.

Credentials come from the environment and nowhere else: E2E_ADMIN_USER (the first
administrator's login name) and E2E_ADMIN_PASSWORD (the password it signs in with). At the
first administrator's very first sign-in, add --first-admin-login: the runner then signs in
with the temporary password the deployment stored and chooses E2E_ADMIN_PASSWORD.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from items import flows, item01_deploy, item10_security, item11_regression
from lib import auth, cmd, config, fixtures, oidc, ui
from lib.browser import open_browser
from lib.evidence import ACCEPTANCE_ITEMS, Item, Masker, State, skip, summarize, verdict_line

TITLES = ACCEPTANCE_ITEMS
ROUND = [2, 3, 4, 5, 8, 6, 7, 9, 12, 10, 11, 1]  # 5 before 8 before 6: one induction at a time, Tier 3 needs documents
BROWSER_ITEMS = {2, 3, 4, 5, 6, 7, 8, 9, 12}
NEEDS_ADMIN_PAGE = {3, 4, 5, 6, 8, 9, 12}  # 9: the health request is made as the administrator
AWS_ITEMS = {1, 10}
MIN_PASSWORD = 12  # the realm's rule for a password a user chooses


def parse(argv: list[str] | None = None) -> tuple[argparse.Namespace, argparse.ArgumentParser]:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cmd.add_target_arguments(ap)
    ap.add_argument("--region", required=True, help="AWS region of the deployment (no default on purpose)")
    ap.add_argument("--profile", help="AWS CLI profile for the steps that call AWS (no default on purpose)")
    ap.add_argument("--base-url", help="the COA entry, https://<address>:<port> (else E2E_BASE_URL)")
    ap.add_argument("--console-url", help="the Launchpad console, where the data pages are (else E2E_CONSOLE_URL)")
    ap.add_argument("--ca-file", help="PEM file of the entry's own CA; the only certificate authority trusted")
    ap.add_argument("--evidence-dir", help="where results go, outside every git checkout (else E2E_EVIDENCE_DIR)")
    ap.add_argument("--fixtures", help="the fixtures file of this deployment (tools/fixtures.py create)")
    ap.add_argument("--run-id", help="lower case, digits, '-'; a new one is made up when not given")
    ap.add_argument("--execute", action="store_true", help="act; without it the plan is printed and nothing is called")
    what = ap.add_argument_group("what to run")
    what.add_argument("--round", action="store_true", help="all twelve items in order, then the teardown rule")
    what.add_argument("--items", default="", help="comma-separated items, run in this order (1 to 12)")
    what.add_argument("--teardown", action="store_true", help="delete the namespaces, sources and user of the run")
    what.add_argument("--summary", action="store_true", help="only regenerate summary.json from the results on disk")
    what.add_argument("--drop", default="", help="delete these sources of the run's namespace first: glue,jdbc,docs")
    what.add_argument(
        "--teardown-after",
        choices=["pass", "always", "never"],
        default="pass",
        help="with --round: delete what the run created when every item passed (default), always, or never",
    )
    what.add_argument(
        "--expect",
        default="all",
        help="items the summary and the exit status are about: 'all' (the twelve, default) or a list "
        "such as 2,3,4 when a subset was intended; an expected item without a result counts as not run",
    )
    who = ap.add_argument_group("sign-in")
    who.add_argument(
        "--first-admin-login",
        action="store_true",
        help="the first administrator has never signed in: use the deployment's temporary password "
        "and choose E2E_ADMIN_PASSWORD",
    )
    who.add_argument("--first-admin-email", help="its e-mail in the console; default <login name>@<realm>.invalid")
    who.add_argument(
        "--console-user", help="the console's built-in administrator (local-admin), who approves a first sign-in"
    )
    who.add_argument("--console-password-parameter", help="SSM parameter holding its password (ends with -<env>)")
    who.add_argument("--launchpad-env", help="the Launchpad environment name, e.g. v3 (for that parameter's name)")
    who.add_argument("--console-workspace", help="the console workspace an approved account is put in")
    one = ap.add_argument_group("item 1 (deployment)")
    one.add_argument("--diff-log", help="output of `cdk diff` taken after the deployment")
    one.add_argument("--second-deploy-log", help="output of a second `cdk deploy`")
    one.add_argument(
        "--expected-change",
        action="append",
        default=[],
        help="a stack that may differ: '<stack regex>', or '<stack regex>=<resource regex>' when only the "
        "resources matching the second (path and logical id of their line in the log) may",
    )
    one.add_argument("--expect-stacks", type=int, default=0, help="minimum number of stacks of the deployment")
    eleven = ap.add_argument_group("item 11 (regression)")
    eleven.add_argument("--regression-repo", help="the coa directory of a checkout set up for tests")
    eleven.add_argument("--gate", help="limiter that prefixes each heavy command of item 11")
    return ap.parse_args(argv), ap


def chosen_items(args, ap) -> list[int]:
    if args.round and args.items:
        ap.error("--round and --items exclude each other")
    if args.round:
        return list(ROUND)
    try:
        items = [int(x) for x in args.items.split(",") if x.strip()]
    except ValueError:
        ap.error(f"--items: not a list of item numbers: {args.items}")
    unknown = [i for i in items if i not in TITLES]
    if unknown:
        ap.error(f"--items: no such acceptance item: {unknown} (they are 1 to 12)")
    return items


def will_teardown(args, ok: bool | None = None) -> bool | None:
    """Whether the run's leftovers are deleted. None: decided by the round's outcome, not known yet."""
    if args.teardown:
        return True
    if not args.round or args.teardown_after == "never":
        return False
    if args.teardown_after == "always":
        return True
    return ok


def plan(args, names: fixtures.Names, items: list[int], viewer_from_environment: bool) -> list[dict]:
    """Every step of this invocation and the calls it makes, in order. Pure: nothing is called."""
    entry = args.base_url or "<E2E_BASE_URL>"
    console = args.console_url or os.environ.get("E2E_CONSOLE_URL") or entry
    steps = [{"step": "ask the target which deployment it is", "calls": [f"GET {entry}/runtime-config.json"]}]
    if args.console_password_parameter and (BROWSER_ITEMS & set(items)):
        steps.append(
            {
                "step": "read the console administrator's password (to approve an account at its first sign-in)",
                "calls": [f"ssm:GetParameter {args.console_password_parameter}"],
            }
        )
    if args.first_admin_login:
        steps.append(
            {
                "step": "read the first administrator's temporary password",
                "calls": [f"secretsmanager:GetSecretValue {names.initial_admin_secret}"],
            }
        )
    if 7 in items and not os.environ.get("E2E_MCP_CLIENT_ID"):
        steps.append(
            {
                "step": "read the id of the external MCP client (item 7)",
                "calls": [f"ssm:GetParameter {names.mcp_client_parameter}"],
            }
        )
    if 9 in items and not viewer_from_environment:
        steps.append(
            {
                "step": "make the user without any grant (item 9) and read its temporary password",
                "calls": [
                    f"lambda:Invoke {names.idp_init_function} (add-user)",
                    f"secretsmanager:GetSecretValue {names.user_secret_prefix}…",
                ],
            }
        )
    for kind in [k for k in args.drop.split(",") if k]:
        steps.append({"step": f"delete the {kind} source of the run's namespace", "calls": [f"browser: {console}"]})
    bind_calls = ["sts:GetCallerIdentity", "glue:GetTags", "glue:TagResource"]
    secret_calls = ["secretsmanager:DescribeSecret", "secretsmanager:TagResource"]
    for n in items:
        if n == 4 and args.fixtures:
            steps.append(
                {
                    "step": f"bind the run's namespace to the test data (tag {names.tag_key})",
                    "calls": bind_calls + secret_calls,
                }
            )
        if n in BROWSER_ITEMS:
            calls = [f"browser: {console}", f"HTTPS: {entry}"]
            if n == 12 and args.fixtures:
                calls += bind_calls
        elif n == 1:
            calls = ["cloudformation:DescribeStacks"]
        elif n == 10:
            calls = ["read-only: s3, opensearch, neptune, rds, ec2, elbv2, apigateway, lambda, ssm"]
            calls.append(f"TCP connect to the entry address from this host ({urlsplit(entry).hostname})")
        else:
            calls = [f"local commands in {args.regression_repo or '<--regression-repo: not given, not-run>'}"]
        steps.append({"step": f"item {n}: {TITLES[n]}", "calls": calls})
    tearing = will_teardown(args)
    if tearing is not False:
        when = "" if tearing else " — only when every item passed (--teardown-after pass)"
        calls = [f"browser: {console} (delete sources, archive and delete namespaces)"]
        if args.fixtures:
            calls += ["glue:UntagResource / TagResource", "secretsmanager:UntagResource / TagResource"]
        if not viewer_from_environment:
            calls.append(f"lambda:Invoke {names.idp_init_function} (delete-user)")
        steps.append({"step": "teardown: what this run id created" + when, "calls": calls})
    steps.append({"step": "summary.json", "calls": []})
    return steps


def needs_aws(args, items: list[int], viewer_from_environment: bool) -> list[str]:
    """Why this invocation opens an AWS session; empty when it does not."""
    why = [f"item {n}" for n in items if n in AWS_ITEMS]
    if args.console_password_parameter and (BROWSER_ITEMS & set(items)):
        why.append("the console administrator's password")
    if args.first_admin_login:
        why.append("--first-admin-login")
    if 7 in items and not os.environ.get("E2E_MCP_CLIENT_ID"):
        why.append("item 7's client id")
    if 9 in items and not viewer_from_environment:
        why.append("item 9's user")
    if args.fixtures and ({4, 12} & set(items) or will_teardown(args) is not False):
        why.append("binding the namespaces to the test data")
    if will_teardown(args) is not False and not viewer_from_environment:
        why.append("deleting the run's user")
    return why


def recorded_namespaces(state: dict) -> list[dict]:
    """The namespaces a run recorded as its own, with what a teardown does about each:
    ``{"name", "id", "kind", "sources": [{"name", "id"}]}``. Also one that failed its checks."""
    found = []
    for key in ("ns", "ns_zh"):
        ns = state.get(key) or state.get(key + "_created")
        if not ns:
            continue
        sources = [state.get(f"{ns['id']}:{k}") for k in ("glue", "jdbc", "docs")]
        found.append(
            {
                "name": ns["name"],
                "id": ns["id"],
                "kind": "zh" if key == "ns_zh" else "en",
                "sources": [{"name": s["name"], "id": s["id"]} for s in sources if s],
            }
        )
    return found


def teardown_would_delete(args, names: fixtures.Names, doc: dict | None, viewer_from_environment: bool) -> dict:
    """What `--teardown` of this run id would delete, by name, from the run's own record on
    this machine. Pure: the record is a local file; nothing is asked of the deployment."""
    record = config.evidence_base() / (args.run_id or "") / "state.json"
    if not (args.run_id and record.is_file()):
        return {"record": str(record), "found": False, "nothing to delete": "this run id has no record here"}
    state = json.loads(record.read_text(encoding="utf-8"))
    namespaces = []
    for ns in recorded_namespaces(state):
        row = {
            "archive and delete the namespace": f"{ns['name']} ({ns['id']})",
            "after deleting its sources": [s["name"] for s in ns["sources"]],
        }
        if doc:
            databases, secret = fixtures._targets(doc, ns["kind"])
            row[f"then take {ns['id']} out of the tag {names.tag_key} of"] = [
                *(f"Glue database {d}" for d in databases),
                *(["the JDBC source's secret"] if secret else []),
            ]
        namespaces.append(row)
    viewer = (state.get("viewer") or {}).get("email")
    return {
        "record": str(record),
        "found": True,
        "namespaces": namespaces,
        "user at the identity provider": viewer if viewer and not viewer_from_environment else None,
        "condition": "each namespace only when the deployment lists exactly one of that name, with that id",
    }


def listed_namespaces(cfg, page) -> list[dict]:
    """Every namespace the signed-in administrator's session lists, as ``{"name", "id"}``."""
    api = oidc.console_endpoints(cfg)["api"]
    rows, token = [], None
    for _ in range(100):
        got = auth.session_request(
            page, cfg, "GET", api + "namespaces" + (f"?nextToken={quote(token)}" if token else "")
        )
        if got["http_status"] != 200 or not isinstance(got["json"], dict):
            raise RuntimeError(f"the namespace list could not be read (HTTP {got['http_status']})")
        rows += got["json"].get("namespaces") or []
        token = got["json"].get("nextToken")
        if not token:
            return [{"name": r.get("displayName") or r.get("name"), "id": r.get("namespaceId")} for r in rows]
    raise RuntimeError("the namespace list did not end after 100 pages")


def teardown(cfg, page, state: State, masker: Masker) -> tuple[int, list[dict]]:
    """Deletes sources, then archives and deletes the namespaces this run id created.

    A namespace is touched only when the deployment lists exactly one of its name and that one
    has the id the run recorded (`cmd.teardown_namespace_problem`): the pages work by name.
    One that is listed under neither is gone already. A refused namespace is left as it is,
    sources included, and the teardown fails."""
    report = []
    nss = ui.Namespaces(page)
    for ns in recorded_namespaces(state.data):
        entry = {"namespace": ns["name"], "id": ns["id"], "kind": ns["kind"], "sources": {}}
        try:
            listed = listed_namespaces(cfg, page)  # read again for each: the first deletion changed it
            problem = cmd.teardown_namespace_problem(ns, listed)
        except Exception as e:  # noqa: BLE001 - a list that cannot be read permits nothing
            listed, problem = [], f"{type(e).__name__}: {str(e)[:200]}"
        if problem:
            entry["result"] = f"refused: {problem}"
        elif cmd.teardown_namespace_gone(ns, listed):
            entry["result"] = "gone"
        if "result" in entry:
            report.append(entry)
            print(json.dumps(masker.obj(entry), ensure_ascii=False), flush=True)
            continue
        src = ui.Sources(page, ns["id"])
        for k in ("glue", "jdbc", "docs"):
            s = state.get(f"{ns['id']}:{k}")
            if not s:
                continue
            try:
                src.delete(s["id"])
                entry["sources"][s["name"]] = "deleted"
            except Exception as e:
                entry["sources"][s["name"]] = f"left to the namespace deletion ({type(e).__name__}: {str(e)[:120]})"
        try:
            if "Archived" not in nss.status(ns["name"]) and "Delete failed" not in nss.status(ns["name"]):
                nss.archive(ns["name"])
            entry["result"] = nss.delete(ns["name"])
        except Exception as e:
            entry["result"] = f"error: {type(e).__name__}: {str(e)[:300]}"
        entry["requests"] = ui.drain_evidence()
        report.append(entry)
        print(json.dumps(masker.obj(entry), ensure_ascii=False), flush=True)
    out = cfg.evidence_dir / "teardown.json"
    out.write_text(json.dumps(masker.obj(report), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return (0 if all(e.get("result") in ("gone", "deleted") for e in report) else 1), report


class Steps:
    """What the runner did beside the items, for the summary: each step, its outcome and its time.

    Kept in steps.json of the run directory, so the steps of an earlier invocation of the same
    run (the round, before one item was repeated) stay in the summary."""

    def __init__(self, cfg, masker: Masker):
        self.masker, self.path, self.rows, self.failed = masker, cfg.evidence_dir / "steps.json", [], []
        if self.path.exists():
            with contextlib.suppress(ValueError):
                self.rows = json.loads(self.path.read_text(encoding="utf-8"))

    def add(self, row: dict) -> None:
        row = self.masker.obj({"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **row})
        self.rows.append(row)
        if row["status"] != "done":
            self.failed.append(row["step"])
        self.path.write_text(json.dumps(self.rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(
            f"-- {row['step']}: {row['status']}" + (f" — {row.get('detail', '')}" if row["status"] == "failed" else "")
        )

    def run(self, name: str, action) -> bool:
        began = time.time()
        row = {"step": name, "status": "done"}
        try:
            row["detail"] = action()
        except Exception as e:  # noqa: BLE001 - a step that fails is recorded; the items say what it cost
            row.update(status="failed", detail=f"{type(e).__name__}: {str(e)[:400]}")
        row["seconds"] = round(time.time() - began)
        self.add(row)
        return row["status"] == "done"


def explicit_environment(args) -> None:
    """What was given on the command line goes where the items read it (lib/config.py)."""
    if args.base_url:
        os.environ["E2E_BASE_URL"] = args.base_url
    for name, value in (
        ("E2E_CONSOLE_URL", args.console_url),
        ("E2E_CONSOLE_USER", args.console_user),
        ("E2E_CONSOLE_WORKSPACE", args.console_workspace),
        ("E2E_ADMIN_EMAIL", args.first_admin_email),
    ):
        if value:
            os.environ[name] = value
    if args.ca_file:
        os.environ["E2E_TLS"], os.environ["E2E_CA_FILE"] = "ca", str(Path(args.ca_file).expanduser())
    if args.evidence_dir:
        os.environ["E2E_EVIDENCE_DIR"] = args.evidence_dir
    if args.run_id:
        os.environ["E2E_RUN_ID"] = args.run_id


def print_summary(s: dict) -> None:
    for r in s["items"]:
        took = f"{r['seconds']:>5}s" if r.get("seconds") is not None else "      "
        line = f"  item {r['item']:>2}: {r['outcome']:24} {took}  {r['title']}"
        if r["reason"]:
            line += f" — {r['reason'][:160]}"
        print(line)
        for k, v in (r.get("highlights") or {}).items():
            print(f"           {k}: {v}")
        if r.get("recorded_not_judged"):
            print(
                f"           recorded, not judged: {len(r['recorded_not_judged'])} observation(s), named in result.json"
            )
    for o in s.get("not_passing_outside_the_expected_items") or []:
        print(f"  item {o['item']:>2}: {o['status']} — outside the expected items, and it counts: {o['reason'][:160]}")
    for name, value in (s.get("left_behind") or {}).items():
        print(f"  left behind — {name}: {value}")
    print("  " + verdict_line(s))
    print(f"  evidence: {s['evidence_dir']}")


def main(argv: list[str] | None = None) -> int:
    args, ap = parse(argv)
    cmd.require_target(args)  # no deployment named, or a frozen one: stop before anything is read
    names = fixtures.Names(args.prefix, args.env)
    items = chosen_items(args, ap)
    explicit_environment(args)
    config.evidence_base()  # given, and outside every checkout: refused here, before anything is asked
    drop = [k for k in args.drop.split(",") if k]
    acting = bool(items or args.teardown or drop)
    viewer_from_environment = bool(os.environ.get("E2E_VIEWER_USER"))
    doc = None
    if args.fixtures:
        doc = fixtures.load(args.fixtures, names, args.region)
        os.environ.update(fixtures.environment(doc))
    # Neither the system's trust store nor "ignore": a run that judges a deployment knows whose entry it reached.
    if acting and urlsplit(os.environ.get("E2E_BASE_URL", "")).scheme == "https" and os.environ.get("E2E_TLS") != "ca":
        cmd.refuse(
            "e2e-cn", "no --ca-file was given: the entry's certificate is checked against its own CA and no other"
        )

    if acting and not args.execute:
        rehearsal = {
            "mode": "rehearsal: nothing was called; add --execute to act",
            "deployment": names.deployment,
            "region": args.region,
            "target": os.environ.get("E2E_BASE_URL"),
            "console": os.environ.get("E2E_CONSOLE_URL"),
            "evidence": str(config.evidence_base()),
            "items": items,
            "steps": plan(args, names, items, viewer_from_environment),
        }
        if args.teardown:
            rehearsal["teardown_would_delete"] = teardown_would_delete(args, names, doc, viewer_from_environment)
        print(json.dumps(rehearsal, indent=2, ensure_ascii=False))
        return 0

    cfg = config.load()
    expected = None if args.expect == "all" else [int(x) for x in args.expect.split(",") if x.strip()]
    if not acting:
        s = summarize(cfg, expected)
        print_summary(s)
        return 0 if s["ok"] else 1

    aws_reasons = needs_aws(args, items, viewer_from_environment)
    if aws_reasons and not args.profile:
        cmd.refuse("e2e-cn", f"no --profile was given and these call AWS: {', '.join(aws_reasons)}")
    if args.console_password_parameter:
        problem = cmd.console_parameter_problem(args.console_password_parameter, args.launchpad_env)
        if problem:
            cmd.refuse("e2e-cn", problem)
    if args.first_admin_login and len(cfg.admin_password or "") < MIN_PASSWORD:
        cmd.refuse(
            "e2e-cn",
            f"--first-admin-login chooses E2E_ADMIN_PASSWORD as the administrator's password, "
            f"and it must have at least {MIN_PASSWORD} characters",
        )
    # Before the first step: is the target the deployment that was named?
    cmd.require_same_deployment(cfg, args, oidc.runtime_config)
    session = cmd.session(args) if aws_reasons else None
    masker = Masker(cfg.secrets)
    state = State(cfg)
    steps = Steps(cfg, masker)
    note = "unified sign-in (the platform's own identity provider), entry with its own CA"
    print(f"run {cfg.run_id} -> {cfg.base_url} [{names.deployment}; tls={cfg.tls}] evidence: {cfg.evidence_dir}")

    if args.console_password_parameter and (BROWSER_ITEMS & set(items)):

        def console_password():
            answer = session.client("ssm").get_parameter(Name=args.console_password_parameter, WithDecryption=True)
            cfg.console_password = answer["Parameter"]["Value"]
            masker.add(cfg.console_password)
            return f"read from {args.console_password_parameter}"

        steps.run("read the console administrator's password", console_password)

    if args.first_admin_login:
        # The temporary password signs in once; the password given in the environment is then chosen.
        def first_login():
            cfg.admin_new_password = cfg.admin_password
            cfg.admin_password = fixtures.secret_value(session, names.initial_admin_secret)
            masker.add(cfg.admin_password)
            return f"temporary password read from {names.initial_admin_secret}"

        if not steps.run("read the first administrator's temporary password", first_login):
            cmd.refuse("e2e-cn", "the temporary password could not be read (see the step above)")

    if 7 in items and not cfg.mcp_client_id:
        # The client a person's own MCP client signs in at: the deployment says which, as it
        # says to the product's MCP proxy. Not a secret. Without it item 7 is not-run.
        def mcp_client():
            cfg.mcp_client_id = session.client("ssm").get_parameter(Name=names.mcp_client_parameter)["Parameter"][
                "Value"
            ]
            return f"{cfg.mcp_client_id}, read from {names.mcp_client_parameter}"

        steps.run("read the id of the external MCP client", mcp_client)

    def viewer():
        made = fixtures.provision_viewer(session, names, cfg.run_id)
        cfg.viewer_user, cfg.viewer_password = made["email"], made["password"]
        cfg.viewer_new_password = fixtures.new_password()
        masker.add(cfg.viewer_password)
        masker.add(cfg.viewer_new_password)
        state.set("viewer", {"email": made["email"]})
        return f"{made['email']}, no group"

    def bind(which: str, ns: dict):
        if not (doc and session):
            return "no fixtures file: nothing bound"
        return fixtures.bind(session, names, doc, ns["id"], which)

    # Asked once, before the browser first opens: is there a console at the target to drive?
    console: dict = {}

    def no_console() -> str | None:
        if "problem" not in console:
            console["problem"] = oidc.console_problem(cfg)
        return console["problem"]

    with contextlib.ExitStack() as stack:
        browser: dict = {}

        def page():
            """The run's one signed-in page; the browser opens when a step first needs it."""
            if not browser:
                _browser, new_context, tls_facts = stack.enter_context(open_browser(cfg))
                ctx = new_context()
                stack.callback(ctx.close)
                browser.update(new_context=new_context, tls_facts=tls_facts, page=ctx.new_page(), signed_in=False)
            return browser["page"]

        def ensure_admin():
            if not page() or browser["signed_in"]:
                return
            auth.sign_in_admin(page(), cfg)
            masker.add(cfg.admin_password)
            browser["signed_in"] = True

        if drop and no_console():
            cmd.refuse("e2e-cn", f"the data pages cannot be driven with a browser: {no_console()}")
        for k in drop:  # lets an item be repeated: remove the source it registered before
            ns = state.get("ns")
            rec = state.get(f"{ns['id']}:{k}") if ns else None
            if rec:
                ensure_admin()
                ui.Sources(page(), ns["id"]).delete(rec["id"])
                state.set(f"{ns['id']}:{k}", None)
                print(f"deleted source {rec['name']}", flush=True)

        for n in items:
            if n == 1:
                argv1 = [*deployment_arguments(args, cfg), "--expect-stacks", str(args.expect_stacks)]
                for flag, value in (("--diff-log", args.diff_log), ("--second-deploy-log", args.second_deploy_log)):
                    argv1 += [flag, value] if value else []
                for pattern in args.expected_change:
                    argv1 += ["--expected-change", pattern]
                item01_deploy.main(argv1)
                continue
            if n == 10:
                target = urlsplit(cfg.base_url)
                port = target.port or 443
                item10_security.main(
                    [*deployment_arguments(args, cfg), "--entry-port", str(port), "--probe-host", target.hostname]
                )
                continue
            if n == 11:
                if not args.regression_repo:
                    with Item(cfg, 11, TITLES[11], masker, note):
                        skip("no --regression-repo given: the checkout to synthesize and test was not named")
                    continue
                argv11 = ["--repo", args.regression_repo, "--prefix", args.prefix, "--env", args.env]
                argv11 += ["--region", args.region, "--run-id", cfg.run_id]
                item11_regression.main(argv11 + (["--gate", args.gate] if args.gate else []))
                continue
            if no_console():
                with Item(cfg, n, TITLES[n], masker, note):
                    skip(f"the data pages cannot be driven with a browser: {no_console()}")
                continue
            if n == 9 and not viewer_from_environment and session:
                steps.run("make the user without any grant for item 9", viewer)
            if n == 4 and state.get("ns"):
                steps.run("bind the run's namespace to the test data", lambda: bind("en", state.get("ns")))
            with Item(cfg, n, TITLES[n], masker, note) as it:
                it.collect = ui.drain_evidence
                if n == 2:
                    page()
                    flows.item2_login(it, cfg, browser["page"], browser["tls_facts"])
                    masker.add(cfg.admin_password)
                    browser["signed_in"] = it.checks and all(c["status"] == "pass" for c in it.checks[:3])
                    continue
                if n in NEEDS_ADMIN_PAGE:
                    ensure_admin()
                if n == 3:
                    flows.item3_namespace(it, cfg, page(), state)
                elif n == 4:
                    flows.item4_scan(it, cfg, page(), state)
                elif n == 5:
                    flows.item5_model(it, cfg, page(), state)
                elif n == 6:
                    flows.item6_playground(it, cfg, page(), state)
                elif n == 7:
                    page()
                    flows.item7_mcp(it, cfg, browser["new_context"], state)
                    masker.add(cfg.admin_password)
                elif n == 8:
                    flows.item8_documents(it, cfg, page(), state)
                elif n == 9:
                    flows.item9_permissions(it, cfg, page(), browser["new_context"], state)
                elif n == 12:

                    def bind_zh(item, ns):
                        item.observe("Chinese namespace bound to the Chinese test data", masker.obj(bind("zh", ns)))

                    flows.item12_zh(it, cfg, page(), state, bind=bind_zh)
            if it.status == "fail" and browser:
                it.shot(browser["page"], "state at failure", full_page=True)
                it.write()

        s = summarize(cfg, expected)
        left = {}
        tearing = will_teardown(args, s["ok"])
        if tearing and no_console():
            steps.add({"step": "teardown: namespaces and sources", "status": "failed", "detail": no_console()})
            tearing = False
        if tearing:
            ensure_admin()
            rc, report = teardown(cfg, page(), state, masker)
            kept = {e["namespace"]: e.get("result") for e in report if e.get("result") not in ("gone", "deleted")}
            # A teardown that did not finish says which namespace stayed and why. The step is
            # recorded either way, so the steps after it still run.
            steps.add(
                {"step": "teardown: namespaces and sources", "status": "failed", "detail": f"not deleted: {kept}"}
                if rc
                else {"step": "teardown: namespaces and sources", "status": "done"}
            )
            for entry in report:
                if entry.get("result") not in ("gone", "deleted"):
                    left[f"namespace {entry['namespace']}"] = entry.get("result")
                    continue
                steps.run(
                    f"unbind namespace {entry['namespace']} from the test data",
                    lambda entry=entry: (
                        fixtures.unbind(session, names, doc, entry["id"], entry["kind"]) if doc and session else None
                    ),
                )
            removed = (
                state.get("viewer")
                and session
                and steps.run("delete the run's user", lambda: fixtures.remove_viewer(session, names, cfg.run_id))
            )
            if removed:
                state.set("viewer", None)
        for key in ("ns", "ns_zh"):
            ns = state.get(key) or state.get(key + "_created")
            if ns and not tearing:
                left[f"namespace {ns['name']}"] = "kept; delete with --run-id … --teardown --execute"
        if state.get("viewer"):
            left[f"user {state.get('viewer')['email']}"] = "kept; deleted by --teardown"

    s = summarize(
        cfg,
        expected,
        {"deployment": {"prefix": args.prefix, "env": args.env, "region": args.region}, "steps": steps.rows}
        | ({"left_behind": left} if acting else {}),
    )
    print_summary(s)
    if args.teardown and not items:
        return 0 if not left and not steps.failed else 1
    return 0 if s["ok"] else 1


def deployment_arguments(args, cfg) -> list[str]:
    """What items 1 and 10 are told about the deployment and the run."""
    named = ["--profile", args.profile, "--region", args.region, "--prefix", args.prefix, "--env", args.env]
    return [*named, "--run-id", cfg.run_id]


if __name__ == "__main__":
    sys.exit(main())
