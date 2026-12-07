"""A whole round of the twelve items, offline: run.py as it is, against a stand-in account,
a stand-in entry answering over HTTPS with its own CA, and a scripted console.

What is real here: the runner (arguments, guard, plan, order, steps, teardown rule, summary),
the fixtures tool and library, items 1, 10 and 11 as they are (on the stand-in account and a
stand-in toolchain), the question "which deployment are you" and the query trace history
calls (real HTTPS requests to the stand-in entry). What is scripted: the nine browser-driven
items, each reduced to what it hands the next one and to the conditions the runner has to
have met before it (the namespace bound to the test data, the right password in use).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("playwright")  # run.py imports the browser helpers

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
import fakes

import run
from items import flows
from lib import auth, cmd, judge, oidc, tls

spec = importlib.util.spec_from_file_location("fixtures_tool_for_round", ROOT / "tools/fixtures.py")
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

CHOSEN = "Chosen-Admin-Password-1"
TEMPORARY = "Temp-Admin-Password-1"
QUESTIONS = ["What is the total amount of PAID orders?", "How many suppliers are rated 5?"]


class Console:
    """The nine browser-driven items, scripted. Each records the checks the runner must have made possible."""

    def __init__(self, account: fakes.Account, entry: fakes.Entry):
        self.account, self.entry = account, entry
        self.idp = fakes.IdentityProvider(account)
        self.waits = self.contexts = self.contexts_closed = 0
        self.order: list[int] = []
        self.mcp_client = "item 7 did not run"
        self.fail: set[int] = set()
        self.deleted: list[str] = []
        self.listed: dict[str, str] = {}  # the deployment's namespaces: id -> name

    def list_namespaces(self, _cfg, _page):
        """What the namespace list answers the administrator's session (run.listed_namespaces)."""
        return [{"name": name, "id": ident} for ident, name in self.listed.items()]

    # -- the browser
    @contextmanager
    def open_browser(self, _cfg):
        yield None, lambda **_kw: fakes.Context(self), {"mode": "ca", "verified_against_ca": True}

    def sign_in_admin(self, page, cfg, on_idp_page=None):
        self.console_admin = (cfg.console_user, cfg.console_password, cfg.console_workspace)
        changed = self.idp.sign_in(cfg.admin_user, cfg.admin_password, cfg.admin_new_password)
        auth.settle_admin_password(cfg, changed)
        page.token = "token-of-the-administrator"
        self.entry.managers.add(page.token)

    def _done(self, it, n: int, what: str) -> None:
        self.order.append(n)
        it.check(f"scripted: {what}", n not in self.fail)

    def _bound(self, cfg, database: str, ns: dict) -> bool:
        return ns["id"] in self.account.databases[database]["tags"].get("coa3:namespace", "").split()

    # -- the items
    def item2(self, it, cfg, page, tls_facts):
        it.observe("certificate handling", tls_facts)
        self.sign_in_admin(page, cfg)
        it.check("sign-in form is served by the self-hosted realm under the entry", True)
        it.check("user menu shown after sign-in", True)
        self._done(it, 2, "home page renders")

    def item3(self, it, cfg, page, state):
        ns = {"name": cfg.name("ns"), "id": str(uuid.uuid4()), "language": "en"}
        self.listed[ns["id"]] = ns["name"]
        state.set("ns", ns)
        self._done(it, 3, "namespace created")

    def item4(self, it, cfg, page, state):
        ns = state.get("ns") or flows.skip("no namespace from item 3")
        it.check("the run's parameters come from the fixtures file", cfg.glue_database == "coa3_v3_e2e_retail_en")
        it.require("Glue database is registered to the namespace (its tag)", self._bound(cfg, cfg.glue_database, ns))
        secret = self.account.secrets["coa3/v3/e2e/jdbc-supply"]
        it.check("the JDBC secret named is the deployment's", cfg.jdbc_secret_arn == secret["arn"])
        it.require(
            "JDBC secret is bound to the namespace (its tag)", ns["id"] in secret["tags"].get("coa3:namespace", "")
        )
        for kind in ("glue", "jdbc"):
            state.set(f"{ns['id']}:{kind}", {"id": str(uuid.uuid4()), "name": cfg.name(kind)})
        self._done(it, 4, "both sources scanned and approved")

    def item5(self, it, cfg, page, state):
        self._done(it, 5, "proposal accepted")

    def item8(self, it, cfg, page, state):
        ns = state.get("ns")
        state.set(f"{ns['id']}:docs", {"id": str(uuid.uuid4()), "name": cfg.name("docs")})
        self._done(it, 8, "documents ingested")

    def item6(self, it, cfg, page, state):
        ns = state.get("ns")
        self.entry.asked[ns["id"]] = list(QUESTIONS)
        flows.check_trace_history(it, cfg, page, ns, [{"question": q} for q in QUESTIONS])  # the real check
        self._done(it, 6, "questions answered")

    def item7(self, it, cfg, new_context, state):
        # The external client signs in on its own, in a fresh context, with the password in use NOW.
        self.mcp_client = run.oidc.endpoints(cfg)["mcp_client_id"]  # read the way the real item reads it
        changed = self.idp.sign_in(cfg.admin_user, cfg.admin_password, cfg.admin_new_password)
        auth.settle_admin_password(cfg, changed)
        self._done(it, 7, "tools listed and called")

    def item9(self, it, cfg, page, new_context, state):
        if not (cfg.viewer_user and cfg.viewer_password):
            it.incomplete("non-admin part not run: no user")
            return
        changed = self.idp.sign_in(cfg.viewer_user, cfg.viewer_password, cfg.viewer_new_password)
        it.check("the non-admin chose a password at its first sign-in", changed)
        ns = state.get("ns")
        payload = {"action": "listQueryTraces", "namespace": ns["id"], "limit": 100, "profile": {}}
        viewer = fakes.Page(self)  # the viewer's own signed-in page
        viewer.token = "token-of-the-viewer"
        call = auth.session_serve_action(viewer, cfg, oidc.console_endpoints(cfg)["serve"], payload)
        it.check(*judge.trace_history_refused(call))  # the real judgement on a real answer
        self._done(it, 9, "non-admin restricted")

    def item12(self, it, cfg, page, state, bind=None):
        ns = {"name": cfg.name("zh"), "id": str(uuid.uuid4()), "language": "zh"}
        self.listed[ns["id"]] = ns["name"]
        state.set("ns_zh", ns)
        bind(it, ns)
        it.require("Chinese Glue database is registered to the namespace", self._bound(cfg, cfg.zh_glue_database, ns))
        state.set(f"{ns['id']}:glue", {"id": str(uuid.uuid4()), "name": cfg.name("glue")})
        self.entry.asked[ns["id"]] = ["已支付订单的总金额是多少？"]
        flows.check_trace_history(it, cfg, page, ns, [{"question": "已支付订单的总金额是多少？"}])
        self._done(it, 12, "Chinese chain complete")

    # -- what the teardown drives
    def namespaces(self, _page):
        console = self

        class Namespaces:
            def status(self, name):
                return f"{name} Active"

            def archive(self, name):
                console.deleted.append(f"archive {name}")

            def delete(self, name):
                console.deleted.append(f"delete {name}")
                for ident in [i for i, n in console.listed.items() if n == name]:  # the page works by name
                    del console.listed[ident]
                return "deleted"

        return Namespaces()

    def sources(self, _page, _namespace_id):
        console = self

        class Sources:
            def delete(self, source_id):
                console.deleted.append("source")

        return Sources()


@pytest.fixture
def world(monkeypatch, tmp_path):
    """One deployment coa3-v3 with its test data made by the real tool, its entry, and a scripted console."""
    for name in [n for n in os.environ if n.startswith(("E2E_", "SCL_", "AWS_"))]:
        monkeypatch.delenv(name)
    account = fakes.Account()
    account.deploy("coa3", "v3")
    monkeypatch.setattr(cmd, "session", lambda args: account.session(profile=args.profile, region=args.region))
    monkeypatch.setattr(tool, "loader_package", lambda _index=None: b"loader package")
    monkeypatch.setattr(tool.time, "sleep", lambda _seconds: None)
    target = ["--prefix", "coa3", "--env", "v3", "--region", fakes.REGION, "--profile", "p"]
    fixtures_file = tmp_path / "outside" / "fixtures.json"
    assert tool.main(["create", *target, "--output", str(fixtures_file), "--execute"]) == 0
    account.calls.clear()
    account.sessions.clear()

    pems = fakes.make_ca(tmp_path)
    entry = fakes.Entry(fakes.runtime_config("coa3", "v3"))
    console = Console(account, entry)
    monkeypatch.setattr(run, "open_browser", console.open_browser)
    monkeypatch.setattr(run.auth, "sign_in_admin", console.sign_in_admin)

    def session_serve_action(page, cfg, url, payload):
        """The signed-in page's request, as the console's back end forwards it: with that user's token."""
        import httpx

        headers = {"Authorization": f"Bearer {page.token}"} if page.token else {}
        answer = httpx.post(url, json=payload, headers=headers, verify=tls.httpx_verify(cfg), timeout=30)
        frame = next((line[6:] for line in answer.text.split("\n") if line.startswith("data: ")), answer.text)
        try:
            return {"http_status": answer.status_code, "answer": json.loads(frame), "text": ""}
        except ValueError:
            return {"http_status": answer.status_code, "answer": None, "text": answer.text[:300]}

    monkeypatch.setattr(run.auth, "session_serve_action", session_serve_action)
    for name in ("item2_login", "item3_namespace", "item4_scan", "item5_model", "item6_playground"):
        monkeypatch.setattr(run.flows, name, getattr(console, name.split("_")[0]))
    for name in ("item7_mcp", "item8_documents", "item9_permissions", "item12_zh"):
        monkeypatch.setattr(run.flows, name, getattr(console, name.split("_")[0]))
    monkeypatch.setattr(run.flows, "TRACE_HISTORY_WAIT", 0)
    monkeypatch.setattr(run.ui, "Namespaces", console.namespaces)
    monkeypatch.setattr(run, "listed_namespaces", console.list_namespaces)
    monkeypatch.setattr(run.ui, "Sources", console.sources)
    monkeypatch.setattr(run.ui, "drain_evidence", dict)

    # Item 10 probes the entry address from this host; item 11 runs the toolchain of a checkout.
    probed = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def connect(address, timeout=None):
        probed.append(address)
        if address[1] != int(entry.base_url.rsplit(":", 1)[1]):
            raise ConnectionRefusedError(111, "refused")
        return Connection()

    # The item's own name `socket` only: the module itself carries the HTTPS requests of this test.
    monkeypatch.setattr(run.item10_security, "socket", SimpleNamespace(create_connection=connect))
    repo, tools = tmp_path / "checkout" / "coa", tmp_path / "bin"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/cn-synth.sh").write_text("#!/bin/sh\n")
    tools.mkdir()
    (tools / "mise").write_text(
        f'#!/bin/sh\necho "$*" >> "{tmp_path}/toolchain"\n'
        'case "$*" in *"nx run-many"*) echo "Successfully ran target test for 14 projects";; esac\n'
    )
    (tools / "mise").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    diff = tmp_path / "outside" / "cdk-diff.txt"
    stacks = sorted(n for n in account.stacks if n != "coa3-v3-e2e-jdbc")
    diff.write_text(
        "".join(f"Stack {n}\nThere were no differences\n\n" for n in stacks)
        + "✨  Number of stacks with differences: 0\n"
    )
    monkeypatch.setenv("E2E_ADMIN_USER", "admin")
    monkeypatch.setenv("E2E_ADMIN_PASSWORD", CHOSEN)
    account.users["admin"] = {"password": CHOSEN, "temporary": False, "groups": ["Admin"]}

    with fakes.running_entry(entry, pems):
        evidence = tmp_path / "outside" / "evidence"
        # The deployment's one public port is the port the stand-in entry happens to listen on.
        port = int(entry.base_url.rsplit(":", 1)[1])
        # One stand-in plays both addresses: the entry (API, realm) and the console (pages, and
        # the runtime configuration its host serves for them).
        entry.runtime_config["authority"] = entry.base_url + "/idp/realms/platform"
        account.load_balancers[0]["ports"] = [port]
        account.security_groups[0]["IpPermissions"] = [fakes._rule(port, "0.0.0.0/0")]

        def runner(*argv, execute=True, run_id="round-1"):
            given = [*target, "--base-url", entry.base_url, "--console-url", entry.base_url, "--ca-file", pems["ca"]]
            given += ["--evidence-dir", str(evidence), "--fixtures", str(fixtures_file), "--run-id", run_id]
            return run.main([*given, *argv, *(["--execute"] if execute else [])])

        runner.account, runner.entry, runner.console, runner.evidence = account, entry, console, evidence
        runner.inputs = ["--diff-log", str(diff), "--expect-stacks", "16", "--regression-repo", str(repo)]
        runner.toolchain, runner.probed, runner.fixtures_file = tmp_path / "toolchain", probed, fixtures_file
        runner.summary = lambda run_id="round-1": json.loads((evidence / run_id / "summary.json").read_text())
        yield runner


def bound(world) -> dict:
    tags = {name: db["tags"].get("coa3:namespace") for name, db in world.account.databases.items()}
    return tags | {"secret": world.account.secrets["coa3/v3/e2e/jdbc-supply"]["tags"].get("coa3:namespace")}


# ── the rehearsal ────────────────────────────────────────────────────────────


def test_a_rehearsed_round_calls_nothing_and_says_what_it_would_call(world, capsys):
    status = world("--round", *world.inputs, execute=False)

    plan = json.loads(capsys.readouterr().out)
    assert status == 0
    assert world.account.sessions == [] and world.account.calls == []
    assert world.entry.requests == [] and world.console.contexts == 0 and world.console.order == []
    assert not world.evidence.exists() and not world.toolchain.exists() and world.probed == []
    assert plan["mode"].startswith("rehearsal") and plan["deployment"] == "coa3-v3"
    assert plan["items"] == [2, 3, 4, 5, 8, 6, 7, 9, 12, 10, 11, 1]
    steps = [s["step"] for s in plan["steps"]]
    assert steps[0] == "ask the target which deployment it is"
    assert (
        steps.index("bind the run's namespace to the test data (tag coa3:namespace)")
        == steps.index("item 4: Scan: Glue source and JDBC source, AI enrichment") - 1
    )
    assert "make the user without any grant (item 9) and read its temporary password" in steps
    assert steps[-2].startswith("teardown: what this run id created — only when every item passed")
    calls = [c for s in plan["steps"] for c in s["calls"]]
    assert "lambda:Invoke coa3-v3-idp-init (add-user)" in calls and "cloudformation:DescribeStacks" in calls
    assert not [c for c in calls if "coa-dev" in c or "/coa/" in c]


# ── the round ────────────────────────────────────────────────────────────────


def test_a_round_runs_the_twelve_items_in_order_and_cleans_up_after_a_pass(world, capsys):
    status = world("--round", *world.inputs)

    said = capsys.readouterr()
    summary = world.summary()
    assert status == 0, said.out[-3000:]
    assert world.console.order == [2, 3, 4, 5, 8, 6, 7, 9, 12]
    assert summary["ok"] is True and summary["not_run"] == []
    assert summary["deployment"] == {"prefix": "coa3", "env": "v3", "region": fakes.REGION}
    assert [r["item"] for r in summary["items"]] == list(range(1, 13))
    for row in summary["items"]:
        assert row["status"] == "pass" and isinstance(row["seconds"], int), row
        assert (world.evidence / "round-1" / row["evidence"] / "result.json").is_file()
    # Items 1, 10 and 11 ran as they are: on the account, on the entry's address, on the toolchain.
    assert world.toolchain.read_text().splitlines()[0] == (
        "exec -- scripts/cn-synth.sh cn-northwest-1 resource_prefix=coa3 env=v3 query_trace_history=true"
    )
    port = int(world.entry.base_url.rsplit(":", 1)[1])
    assert ("127.0.0.1", port) in world.probed and ("127.0.0.1", 22) in world.probed
    stacks = json.loads((world.evidence / "round-1/item01/attempt-01/stacks.json").read_text())
    assert len(stacks) == 16 and "coa3-v3-e2e-jdbc" not in [s["name"] for s in stacks]
    # The steps beside the items, in the summary.
    steps = [(s["step"], s["status"]) for s in summary["steps"]]
    assert steps[:3] == [
        ("read the id of the external MCP client", "done"),
        ("bind the run's namespace to the test data", "done"),
        ("make the user without any grant for item 9", "done"),
    ]
    assert ("teardown: namespaces and sources", "done") in steps and ("delete the run's user", "done") in steps
    # Everything the run created is gone again: namespaces, bindings, the user and its stored password.
    assert world.console.deleted.count("source") == 4
    assert [d for d in world.console.deleted if d.startswith("delete")] == [
        "delete e2e-round-1-ns",
        "delete e2e-round-1-zh",
    ]
    assert set(bound(world).values()) == {None}
    assert sorted(world.account.users) == ["admin"]
    assert not [n for n in world.account.secrets if "idp/users/" in n]
    assert summary["left_behind"] == {}
    assert world.console.contexts == world.console.contexts_closed == 1
    # The target was asked which deployment it is before anything else, over HTTPS with its own CA.
    assert world.entry.requests[0] == "GET /runtime-config.json"
    # One session for the runner, one each for items 10 and 1: all with the profile and region given.
    assert world.account.sessions == [{"profile": "p", "region": fakes.REGION}] * 3
    # No password and no account id on the terminal or in the evidence.
    written = "".join(p.read_text(errors="replace") for p in (world.evidence / "round-1").rglob("*.json"))
    for text in (said.out, said.err, written):
        assert CHOSEN not in text and "Temp-" not in text
    assert fakes.ACCOUNT_ID not in said.out


def test_the_first_administrators_first_sign_in_chooses_the_password_and_later_sign_ins_use_it(world, capsys):
    world.account.users["admin"] = {"password": TEMPORARY, "temporary": True, "groups": ["Admin"]}

    status = world("--round", *world.inputs, "--first-admin-login")

    assert status == 0, capsys.readouterr().out[-3000:]
    assert world.account.users["admin"] == {"password": CHOSEN, "temporary": False, "groups": ["Admin"]}
    admin = [state for user, state in world.console.idp.sign_ins if user == "admin"]
    assert admin[0] == "temporary" and set(admin[1:]) == {"chosen"} and len(admin) >= 2  # item 2, then item 7
    assert world.summary()["steps"][0]["step"] == "read the first administrator's temporary password"
    assert TEMPORARY not in capsys.readouterr().out


def test_without_the_flag_a_temporary_password_stops_the_sign_in_and_says_why(world, capsys):
    world.account.users["admin"] = {"password": TEMPORARY, "temporary": True, "groups": ["Admin"]}

    status = world("--items", "2")

    assert status == 1
    result = json.loads((world.evidence / "round-1/item02/result.json").read_text())
    assert result["status"] == "fail" and "did not sign admin in" in result["reason"]


def test_first_admin_login_needs_a_password_the_realm_accepts(world, monkeypatch, capsys):
    monkeypatch.setenv("E2E_ADMIN_PASSWORD", "short")

    with pytest.raises(SystemExit) as stop:
        world("--items", "2", "--first-admin-login")

    assert stop.value.code == 2 and "at least 12 characters" in capsys.readouterr().err
    assert world.entry.requests == [] and world.account.calls == []


def test_a_round_that_does_not_pass_keeps_what_it_created_and_teardown_removes_it(world, capsys):
    world.console.fail = {5}

    status = world("--round", *world.inputs)

    summary = world.summary()
    assert status == 1 and summary["ok"] is False
    assert [r["item"] for r in summary["items"] if r["status"] != "pass"] == [5]
    assert world.console.deleted == []
    assert sorted(summary["left_behind"]) == [
        "namespace e2e-round-1-ns",
        "namespace e2e-round-1-zh",
        "user e2e-viewer-round-1@example.com",
    ]
    assert bound(world)["coa3_v3_e2e_retail_en"] and bound(world)["secret"]

    assert world("--teardown") == 0

    assert [d for d in world.console.deleted if d.startswith("delete")] == [
        "delete e2e-round-1-ns",
        "delete e2e-round-1-zh",
    ]
    assert set(bound(world).values()) == {None} and sorted(world.account.users) == ["admin"]
    after = world.summary()
    assert after["left_behind"] == {} and after["ok"] is False  # the failed item still stands


def test_one_item_is_run_again_in_the_same_run(world, capsys):
    assert world("--round", *world.inputs, "--teardown-after", "never") == 0
    first = world.summary()
    world.console.order.clear()

    status = world("--items", "6")

    summary = world.summary()
    assert status == 0 and world.console.order == [6]
    row = next(r for r in summary["items"] if r["item"] == 6)
    assert row["outcome"] == "pass on attempt 2 of 2" and row["evidence"] == "item06/attempt-02"
    assert summary["ok"] is True and summary["steps"][: len(first["steps"])] == first["steps"]
    assert sorted(summary["left_behind"]) == ["namespace e2e-round-1-ns", "namespace e2e-round-1-zh"] + [
        "user e2e-viewer-round-1@example.com"
    ]


def test_item_9_run_again_gets_a_user_that_can_sign_in(world):
    """The password the user chose in the round lived in that process only."""
    assert world("--round", *world.inputs, "--teardown-after", "never") == 0

    assert world("--items", "9") == 0

    viewer = [state for user, state in world.console.idp.sign_ins if user.startswith("e2e-viewer")]
    assert viewer == ["temporary", "temporary"]


def test_what_was_not_given_makes_its_item_not_run_not_pass(world, capsys):
    status = world("--round")

    summary = world.summary()
    assert status == 1 and summary["ok"] is False
    assert summary["not_run"] == [1, 11]
    reasons = {r["item"]: r["reason"] for r in summary["items"] if r["status"] == "not-run"}
    assert "second deployment not checked" in reasons[1] and "no --regression-repo given" in reasons[11]
    assert world.console.deleted == []  # not every item passed: nothing is deleted


def test_a_deployment_without_the_query_trace_history_fails_item_6(world):
    world.entry.trace_history = False

    status = world("--items", "2,3,4,6")

    assert status == 1
    result = json.loads((world.evidence / "round-1/item06/result.json").read_text())
    assert result["status"] == "fail"
    assert "query trace history is on: listQueryTraces answers for the run's namespace" in result["reason"]


def test_a_question_missing_from_the_history_fails_item_6(world, monkeypatch):
    monkeypatch.setattr(fakes.Entry, "serve", lambda self, token, payload: (200, {"items": [], "scope": "namespace"}))

    assert world("--items", "2,3,4,6") == 1

    result = json.loads((world.evidence / "round-1/item06/result.json").read_text())
    assert result["reason"] == "a question asked in this item is in the query trace history"


def test_a_namespace_that_was_not_bound_cannot_scan(world, monkeypatch):
    """The control for the binding step: without it the console refuses the Glue database."""
    monkeypatch.setattr(run.fixtures, "bind", lambda *_args: [])

    assert world("--items", "2,3,4") == 1

    result = json.loads((world.evidence / "round-1/item04/result.json").read_text())
    assert "Glue database is registered to the namespace" in result["reason"]


def test_a_namespace_kept_for_other_use_stays_bound_through_a_round(world):
    kept = "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11"
    world.account.databases["coa3_v3_e2e_retail_en"]["tags"]["coa3:namespace"] = kept
    world.account.secrets["coa3/v3/e2e/jdbc-supply"]["tags"]["coa3:namespace"] = kept

    assert world("--round", *world.inputs) == 0

    assert bound(world) == {"coa3_v3_e2e_retail_en": kept, "coa3_v3_e2e_retail_zh": None, "secret": kept}


# ── what stops a round before its first step ─────────────────────────────────


def test_a_target_that_is_another_deployment_stops_the_round(world, capsys):
    world.entry.runtime_config = fakes.runtime_config("coa", "dev")

    with pytest.raises(SystemExit) as stop:
        world("--round", *world.inputs)

    assert stop.value.code == 2
    assert "is not the deployment 'coa3-v3'" in capsys.readouterr().err
    assert world.entry.requests == ["GET /runtime-config.json"]
    assert world.account.calls == [] and world.console.contexts == 0 and world.console.order == []


def test_an_entry_whose_certificate_is_not_from_the_given_ca_stops_the_round(world, tmp_path, capsys):
    other = tmp_path / "another"
    other.mkdir()
    wrong = fakes.make_ca(other)["ca"]

    with pytest.raises(SystemExit) as stop:
        world("--round", *world.inputs, "--ca-file", wrong)

    assert stop.value.code == 2
    assert "could not be asked which deployment it is" in capsys.readouterr().err
    assert world.entry.requests == [] and world.account.calls == [] and world.console.contexts == 0


def test_the_test_data_of_another_deployment_stops_the_round(world, capsys):
    document = json.loads(world.fixtures_file.read_text())
    document["glue"]["en"] = "retail_en"  # a database without the deployment's prefix
    world.fixtures_file.write_text(json.dumps(document))

    with pytest.raises(SystemExit) as stop:
        world("--round", *world.inputs)

    assert stop.value.code == 2
    assert "is not the test data of 'coa3-v3'" in capsys.readouterr().err
    assert world.entry.requests == [] and world.account.calls == []


def test_the_runs_aws_calls_change_only_what_the_run_made_or_was_handed(world):
    assert world("--round", *world.inputs) == 0

    changing = sorted(set(world.account.changing_calls()))
    assert changing == [
        "glue:TagResource",
        "glue:UntagResource",
        "lambda:Invoke",
        "secretsmanager:TagResource",
        "secretsmanager:UntagResource",
    ]


# ── the external MCP client's id ──────────────────────────────────────────────────
# The entry's runtime-config names the audience of the console's tokens (`coa-console`), which
# is no client of the realm: a sign-in with it is answered "Client not found".


def test_item_7_signs_in_at_the_client_the_deployment_names_not_at_the_entrys_client_id(world, capsys):
    assert fakes.runtime_config("coa3", "v3")["clientId"] == "coa-console"

    assert world("--items", "2,3,7", "--expect", "2,3,7", *world.inputs) == 0

    assert world.console.mcp_client == fakes.MCP_CLIENT == "coa-mcp-cli"
    assert "-- read the id of the external MCP client: done" in capsys.readouterr().out
    steps = json.loads((world.evidence / "round-1" / "steps.json").read_text())
    read = next(s for s in steps if s["step"] == "read the id of the external MCP client")
    assert read["detail"] == "coa-mcp-cli, read from /coa3/mcp-client-id"


def test_a_client_id_given_in_the_environment_is_used_and_nothing_is_read(world, monkeypatch):
    monkeypatch.setenv("E2E_MCP_CLIENT_ID", "the-client-given")
    del world.account.parameters["/coa3/mcp-client-id"]

    assert world("--items", "2,3,7", "--expect", "2,3,7", *world.inputs) == 0

    assert world.console.mcp_client == "the-client-given"
    recorded = world.evidence / "round-1" / "steps.json"
    assert not [s for s in (json.loads(recorded.read_text()) if recorded.exists() else []) if "MCP client" in s["step"]]
    assert "ssm:GetParameter" not in world.account.calls


def test_a_deployment_that_does_not_name_the_client_leaves_none_to_sign_in_at(world, capsys):
    """The step fails and says so; the real item 7 then is not-run (tests/test_flows_judgements.py)."""
    del world.account.parameters["/coa3/mcp-client-id"]

    world("--items", "2,3,7", "--expect", "2,3,7", *world.inputs)

    assert world.console.mcp_client is None
    assert "-- read the id of the external MCP client: failed" in capsys.readouterr().out


def test_the_rehearsal_names_the_parameter_item_7_reads(world, capsys, monkeypatch):
    world("--items", "7", *world.inputs, execute=False)
    plan = json.loads(capsys.readouterr().out)
    assert {
        "step": "read the id of the external MCP client (item 7)",
        "calls": ["ssm:GetParameter /coa3/mcp-client-id"],
    } in plan["steps"]

    monkeypatch.setenv("E2E_MCP_CLIENT_ID", "the-client-given")
    world("--items", "7", *world.inputs, execute=False)
    assert "mcp-client-id" not in capsys.readouterr().out


# ── the entry without a console ──────────────────────────────────────────────


def _entry_notice() -> str:
    """The page COA's entry answers its root with (entry/src/coa_entry/notice.py): the entry has no web
    application. A stand-in where the entry's own dependencies are not installed."""
    source = str(ROOT.parent / "entry" / "src")
    sys.path.insert(0, source)
    try:
        from coa_entry.notice import NOTICE_HTML
    except ImportError:
        return "<main><h1>moved</h1></main>"
    finally:
        sys.path.remove(source)
    return NOTICE_HTML


def test_an_address_without_the_console_makes_the_browser_items_not_run_at_once(world):
    """E.g. the COA entry's own address, whose root is a notice: the pages are in the console.
    The nine browser-driven items say why and stop; the three others run as they are."""
    reason = "is not the console's application"
    world.entry.root_page = _entry_notice()

    status = world("--round", *world.inputs)

    summary = world.summary()
    assert status == 1 and summary["ok"] is False
    assert summary["not_run"] == [2, 3, 4, 5, 6, 7, 8, 9, 12]
    assert all(reason in r["reason"] for r in summary["items"] if r["item"] in summary["not_run"])
    assert [r["status"] for r in summary["items"] if r["item"] in (1, 10, 11)] == ["pass", "pass", "pass"]
    assert world.console.contexts == 0 and world.console.order == []
    assert world.entry.requests.count("GET /") == 1  # asked once, not once per item
    # Nothing was made for items that did not run: no user, no binding.
    assert world.account.changing_calls() == [] and sorted(world.account.users) == ["admin"]


# ── a teardown deletes the run's own namespaces and nothing that only carries their name ──────
# The pages find a namespace by its name and ask for that name as the confirmation.


def kept_round(world) -> dict:
    assert world("--round", *world.inputs, "--teardown-after", "never") == 0
    return json.loads((world.evidence / "round-1" / "state.json").read_text())


def test_a_teardown_rehearsal_names_what_it_would_delete_and_calls_nothing(world, capsys):
    state = kept_round(world)
    world.account.calls.clear()
    before = dict(world.console.listed)
    capsys.readouterr()

    assert world("--teardown", execute=False) == 0

    would = json.loads(capsys.readouterr().out)["teardown_would_delete"]
    assert would["found"] is True and world.account.calls == [] and world.console.listed == before
    assert [n["archive and delete the namespace"] for n in would["namespaces"]] == [
        f"e2e-round-1-ns ({state['ns']['id']})",
        f"e2e-round-1-zh ({state['ns_zh']['id']})",
    ]
    assert would["namespaces"][0]["after deleting its sources"] == [
        "e2e-round-1-glue",
        "e2e-round-1-jdbc",
        "e2e-round-1-docs",
    ]
    assert would["namespaces"][0][f"then take {state['ns']['id']} out of the tag coa3:namespace of"] == [
        "Glue database coa3_v3_e2e_retail_en",
        "the JDBC source's secret",
    ]
    assert would["namespaces"][1][f"then take {state['ns_zh']['id']} out of the tag coa3:namespace of"] == [
        "Glue database coa3_v3_e2e_retail_zh"
    ]
    assert would["user at the identity provider"] == "e2e-viewer-round-1@example.com"


def test_a_teardown_rehearsal_of_a_run_without_a_record_says_there_is_nothing(world, capsys):
    assert world("--teardown", execute=False, run_id="never-ran") == 0

    would = json.loads(capsys.readouterr().out)["teardown_would_delete"]
    assert would["found"] is False and "namespaces" not in would


def test_a_namespace_that_only_carries_the_runs_name_is_not_deleted(world, capsys):
    """The run's namespace was deleted by hand and somebody made another of the same name."""
    state = kept_round(world)
    del world.console.listed[state["ns"]["id"]]
    world.console.listed["someone-elses-id"] = "e2e-round-1-ns"

    assert world("--teardown") == 1

    assert (
        "delete e2e-round-1-ns" not in world.console.deleted and "archive e2e-round-1-ns" not in world.console.deleted
    )
    assert world.console.listed["someone-elses-id"] == "e2e-round-1-ns"
    assert world.console.deleted.count("source") == 1  # the Chinese namespace's one; none of the refused one
    assert "delete e2e-round-1-zh" in world.console.deleted
    left = world.summary()["left_behind"]
    assert "is someone-elses-id, not the" in left["namespace e2e-round-1-ns"]
    # the binding of the namespace that was not deleted stays; the other one's is taken out
    assert bound(world)["coa3_v3_e2e_retail_en"] == state["ns"]["id"] and bound(world)["coa3_v3_e2e_retail_zh"] is None


def test_two_namespaces_of_the_runs_name_stop_the_teardown_of_that_namespace(world):
    state = kept_round(world)
    world.console.listed["a-second-one"] = "e2e-round-1-zh"

    assert world("--teardown") == 1

    assert "delete e2e-round-1-zh" not in world.console.deleted
    assert world.console.listed[state["ns_zh"]["id"]] == "e2e-round-1-zh"
    assert "2 namespaces are named 'e2e-round-1-zh'" in world.summary()["left_behind"]["namespace e2e-round-1-zh"]


def test_a_list_that_cannot_be_read_permits_nothing(world, monkeypatch):
    kept_round(world)

    def unreadable(_cfg, _page):
        raise RuntimeError("the namespace list could not be read (HTTP 503)")

    monkeypatch.setattr(run, "listed_namespaces", unreadable)

    assert world("--teardown") == 1

    assert world.console.deleted == [] and set(bound(world).values()) != {None}


def test_a_second_teardown_finds_the_namespaces_gone_and_deletes_nothing(world):
    kept_round(world)
    assert world("--teardown") == 0
    done = list(world.console.deleted)

    assert world("--teardown") == 0

    assert world.console.deleted == done and world.summary()["left_behind"] == {}


def test_a_teardown_without_a_console_says_so_and_keeps_the_record_of_what_is_left(world):
    """What a run created is deleted through the console; without one the leftovers stay listed."""
    assert world("--round", *world.inputs, "--teardown-after", "never") == 0
    world.entry.root_page = "<main><h1>moved</h1></main>"
    contexts = world.console.contexts

    status = world("--teardown")

    summary = world.summary()
    assert status == 1
    assert world.console.contexts == contexts and world.console.deleted == []
    failed = [s for s in summary["steps"] if s["status"] == "failed"]
    assert [s["step"] for s in failed] == ["teardown: namespaces and sources"]
    assert "is not the console's application" in failed[0]["detail"]
    assert sorted(summary["left_behind"]) == [
        "namespace e2e-round-1-ns",
        "namespace e2e-round-1-zh",
        "user e2e-viewer-round-1@example.com",
    ]
    assert bound(world)["coa3_v3_e2e_retail_en"]  # still bound: its namespace still exists


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda e: None, None),  # the control: a console that serves the pages
        (lambda e: setattr(e, "root_page", "<main>a notice</main>"), "is not the console's application"),
        # A console whose host does not provide what the pages read there yet.
        (lambda e: setattr(e, "serves_runtime_config", False), "does not serve /runtime-config.json"),
        (
            lambda e: e.runtime_config.update(authority="https://203.0.113.9:8443/idp/realms/platform"),
            "names the issuer",
        ),
        # The pages only call their own address: an endpoint anywhere else is not the console's to forward.
        (lambda e: e.runtime_config.update(apiEndpoint="https://203.0.113.9:8443/api/"), "names apiEndpoint"),
    ],
)
def test_what_keeps_the_data_pages_from_working_at_an_address_is_named(change, reason, tmp_path):
    pems = fakes.make_ca(tmp_path)
    entry = fakes.Entry(fakes.runtime_config("coa3", "v3"))
    with fakes.running_entry(entry, pems):
        entry.runtime_config["authority"] = entry.base_url + "/idp/realms/platform"
        change(entry)
        cfg = SimpleNamespace(
            base_url=entry.base_url, browser_url=entry.base_url, tls="ca", ca_file=pems["ca"],
            idp_realm_url=entry.base_url + "/idp/realms/platform",
        )  # fmt: skip

        problem = oidc.console_problem(cfg)

    assert (problem is None) if reason is None else (reason in (problem or ""))


# ── the console's built-in administrator ─────────────────────────────────────

CONSOLE_ADMIN = ["--console-user", fakes.CONSOLE_ADMIN, "--console-workspace", "default", "--launchpad-env", "v3"]


def test_the_console_administrators_password_is_read_from_its_parameter_and_not_printed(world, capsys):
    world.account.parameters["launchpad-console-password-v3"] = "Built-In-Administrator-Password-1"
    world.account.secure_parameters.add("launchpad-console-password-v3")

    status = world(
        "--items",
        "2,3",
        "--expect",
        "2,3",
        *CONSOLE_ADMIN,
        "--console-password-parameter",
        "launchpad-console-password-v3",
    )

    said = capsys.readouterr()
    assert status == 0, said.out[-2000:]
    assert world.console.console_admin == (fakes.CONSOLE_ADMIN, "Built-In-Administrator-Password-1", "default")
    assert world.summary()["steps"][0] == world.summary()["steps"][0] | {
        "step": "read the console administrator's password",
        "status": "done",
    }
    written = "".join(p.read_text(errors="replace") for p in (world.evidence / "round-1").rglob("*.json"))
    assert "Built-In-Administrator-Password-1" not in said.out + said.err + written


@pytest.mark.parametrize(
    ("parameter", "env", "reason"),
    [
        ("launchpad-console-password", "v3", "does not end with '-v3'"),  # a name without a suffix
        ("launchpad-console-password-v3", "", "is not given or is a frozen live environment"),
        ("launchpad-console-password-default", "default", "is not given or is a frozen live environment"),
        ("launchpad-console-password-V3", "V3", "is not a Launchpad environment name"),
    ],
)
def test_a_console_password_parameter_of_a_frozen_environment_is_never_read(world, parameter, env, reason, capsys):
    world.account.parameters[parameter] = "another environment's password"
    given = ["--console-user", fakes.CONSOLE_ADMIN, "--console-workspace", "default"]
    given += ["--console-password-parameter", parameter]

    with pytest.raises(SystemExit) as stop:
        world("--items", "2", *given, *(["--launchpad-env", env] if env else []))

    assert stop.value.code == 2 and reason in capsys.readouterr().err
    assert world.account.calls == [] and world.entry.requests == [] and world.console.contexts == 0


def test_a_rehearsal_names_the_console_and_the_parameter_it_would_read(world, capsys):
    given = [*CONSOLE_ADMIN, "--console-password-parameter", "launchpad-console-password-v3"]

    assert world("--round", *world.inputs, *given, execute=False) == 0

    plan = json.loads(capsys.readouterr().out)
    assert plan["console"] == world.entry.base_url
    calls = [c for s in plan["steps"] for c in s["calls"]]
    assert "ssm:GetParameter launchpad-console-password-v3" in calls
    assert f"browser: {world.entry.base_url}" in calls
    assert world.account.calls == [] and world.entry.requests == []
