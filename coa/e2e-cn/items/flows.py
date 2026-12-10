"""The browser-driven acceptance items (2-9, 12) as functions over one signed-in page.

Each function records its checks on the Item it is given. Items 3-8 work on the
namespace of this run (state key 'ns'); item 12 repeats the chain on a second
namespace created with the language option under test (state key 'ns_zh').
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

from lib import auth, judge, oidc, tls, ui
from lib.config import ROOT, SAMPLE
from lib.evidence import Item, State, skip

QUESTIONS = SAMPLE / "questions.json"
MCP_QUERY_QUESTION = "g-en-3"  # asked through the MCP `query` tool; its answer is checked like a Playground answer
DONE_SCAN = ("Pending review", "Approved", "Re-scan ready")
DONE_DOCS = ("Completed", "Approved")
TRACE_HISTORY_WAIT = 45  # seconds a record is given to appear in the list after its query ended


# ------------------------------------------------------------------ item 2
def item2_login(it: Item, cfg, page, tls_facts: dict) -> None:
    """Sign-in at the console through the platform's realm; the data pages work on its session alone."""
    it.observe("certificate handling", tls_facts)
    if not (cfg.admin_user and cfg.admin_password):
        skip("E2E_ADMIN_USER / E2E_ADMIN_PASSWORD not set")
    page.goto("/")
    # Without a session the console goes straight on to the realm's sign-in form: login name and
    # password on one page (the console's own page with a button shows only when it has something to say).
    it.require(
        "signed-out visitor is taken straight to the realm's sign-in form",
        _wait_visible(page.locator(auth.REALM_SIGN_IN_FORM)) and page.url.startswith(cfg.idp_realm_url + "/"),
        page.url.split("?")[0],
    )
    it.shot(page, "sign-in page")
    seen = {}

    def on_idp(p):
        seen["url"] = p.url.split("?")[0]
        it.shot(p, "identity provider form")

    done = auth.sign_in_approved(
        page, cfg, cfg.admin_user, cfg.admin_password, cfg.admin_new_password, auth.admin_email(cfg), on_idp_page=on_idp
    )
    auth.settle_admin_password(cfg, done["changed"])
    it.observe("identity provider page", seen.get("url"))
    it.observe("the identity provider asked for a new password at this sign-in (first sign-in)", done["changed"])
    it.observe("the console account was pending and was approved by the built-in administrator", done["approved"])
    it.check(
        "sign-in form is served by the self-hosted realm under the entry",
        (seen.get("url") or "").startswith(cfg.idp_realm_url + "/"),
        seen.get("url"),
    )
    it.check("the console's shell is shown after sign-in", page.locator(auth.SHELL).first.is_visible())
    # A data page inside the console: it renders only when the page got its own token from the
    # realm without a form and the console's host answered its first API call.
    page.goto("/namespaces")
    rendered = _wait_visible(page.get_by_role("heading", name="Namespaces", level=1), 60_000)
    it.check(
        "a data page renders inside the console for the signed-in user",
        rendered and page.locator(auth.SHELL).count() > 0 and page.locator('[data-testid="coa-root"]').count() > 0,
        page.url.split("?")[0],
    )
    it.check(
        "the realm showed no second sign-in form on the way to the data page",
        "/idp/" not in page.url and page.locator('[data-testid="coa-session-failed"]').count() == 0,
        page.url.split("?")[0],
    )
    it.shot(page, "data page in the console")
    # The page's own way to COA's API: the console's address, the session cookie, nothing else.
    via = oidc.console_endpoints(cfg)
    listed = auth.session_request(page, cfg, "GET", via["api"] + "namespaces")
    it.check(
        "COA's API answers the signed-in user through the console's session",
        listed["http_status"] == 200 and isinstance(listed["json"], dict),
        {"status": listed["http_status"], "answer": "" if listed["http_status"] == 200 else listed["text"][:200]},
    )
    held = auth.tokens_in_browser(page)
    it.check("the browser holds no token (storage and the cookies a script can read)", not held, held)


def _wait_visible(locator, timeout=30_000) -> bool:
    try:
        locator.wait_for(state="visible", timeout=timeout)
        return True
    except Exception:
        return False


# ------------------------------------------------------------------ item 3
def _verify_namespace(it: Item, page, name: str, language: str) -> str:
    """Opens the namespace's detail page and requires it to be Active in the chosen language.
    Returns its id. A namespace that fails either check is not handed to the later items."""
    ns_id = ui.Namespaces(page).open(name)
    detail = page.locator("main").inner_text()
    it.shot(page, "namespace detail")
    active = re.search(r"\bActive\b", detail) is not None
    shows_language = f"({language})" in detail
    it.check("namespace is Active", active, detail[:300])
    it.check("namespace shows the chosen language", shows_language, f"looked for ({language})")
    if not (active and shows_language):
        raise AssertionError(f"namespace {name} is not Active in language {language}; it is not used by later items")
    return ns_id


def item3_namespace(it: Item, cfg, page, state: State, key: str = "ns", language: str | None = None) -> dict:
    language = language or cfg.ns_language
    name = cfg.name("zh" if key == "ns_zh" else "ns")
    # `key` holds a namespace that passed the checks below; `key_created` one that exists but
    # may not have (kept so that clean-up finds it, and so that a rerun does not create a second).
    earlier = state.get(key) or state.get(key + "_created")
    if earlier:
        it.observe("namespace created by an earlier attempt of this run is reused", earlier)
        it.require("namespace of this run exists", name in ui.Namespaces(page).status(name), f"{name} not in the list")
        it.check("namespace was created with the language asked for", earlier.get("language") == language, earlier)
        ns_id = _verify_namespace(it, page, name, language)
        info = {"name": name, "id": ns_id, "language": language}
        state.set(key, info)
        return info
    ns = ui.Namespaces(page)
    options = ns.language_options()
    it.observe("language options offered", options)
    it.require(f"language option '{language}' is offered", any(f"({language})" in o for o in options), options)
    state.set(key + "_requested", {"name": name, "language": language})  # known before it exists, for clean-up
    ns.create(name, language, on_form=lambda p: it.shot(p, f"create namespace {language}"))
    it.shot(page, "namespace in list")
    it.check("namespace created and listed", True, name)
    state.set(key + "_created", {"name": name, "id": ns.open(name), "language": language})
    ns_id = _verify_namespace(it, page, name, language)
    info = {"name": name, "id": ns_id, "language": language}
    state.set(key, info)
    it.observe("namespace", info)
    return info


# ------------------------------------------------------------------ item 4
def scan_glue(it: Item, cfg, page, state: State, ns: dict, database: str, key: str = "glue") -> str | None:
    if not (cfg.glue_catalog_id and database):
        it.incomplete("Glue source not run: E2E_GLUE_CATALOG_ID / database not set")
        return None
    src = ui.Sources(page, ns["id"])
    name = cfg.name(key)
    existing = state.get(f"{ns['id']}:{key}")
    if existing:
        it.observe(f"{key}: source registered by an earlier attempt of this run is reused", existing["id"])
        _finish_scan(it, cfg, page, src, existing["id"], key)
        return existing["id"]
    src.fill_glue(name, cfg.glue_catalog_id, database, cfg.glue_region)
    it.shot(page, f"{key} connection form")
    src.to_review()
    it.shot(page, f"{key} review step")
    sid = src.submit(name)
    state.set(f"{ns['id']}:{key}", {"id": sid, "name": name})
    it.check(f"{key}: source registered", True, sid)
    _finish_scan(it, cfg, page, src, sid, key)
    return sid


def scan_jdbc(it: Item, cfg, page, state: State, ns: dict, key: str = "jdbc") -> str | None:
    if not (cfg.jdbc_host and cfg.jdbc_database and cfg.jdbc_secret_arn):
        it.incomplete("JDBC source not run: E2E_JDBC_HOST / E2E_JDBC_DATABASE / E2E_JDBC_SECRET_ARN not set")
        return None
    src = ui.Sources(page, ns["id"])
    name = cfg.name(key)
    existing = state.get(f"{ns['id']}:{key}")
    if existing:
        it.observe(f"{key}: source registered by an earlier attempt of this run is reused", existing["id"])
        _finish_scan(it, cfg, page, src, existing["id"], key)
        return existing["id"]
    src.fill_jdbc(
        name,
        cfg.jdbc_engine,
        cfg.jdbc_host,
        cfg.jdbc_port,
        cfg.jdbc_database,
        cfg.jdbc_secret_arn,
        cfg.jdbc_schema_filter,
    )
    it.shot(page, f"{key} connection form")
    src.to_review()
    it.shot(page, f"{key} review step")
    if not cfg.jdbc_submit:
        src.cancel()
        it.check(f"{key}: wizard reaches the review step", True)
        it.incomplete(
            "JDBC source filled in up to the review step and cancelled (E2E_JDBC_SUBMIT=0): not registered, not scanned"
        )
        return None
    sid = src.submit(name)
    state.set(f"{ns['id']}:{key}", {"id": sid, "name": name})
    it.check(f"{key}: source registered", True, sid)
    _finish_scan(it, cfg, page, src, sid, key)
    return sid


def _finish_scan(it: Item, cfg, page, src: ui.Sources, sid: str, key: str) -> None:
    last = {}

    def tick(text):
        if text != last.get("t"):
            last["t"] = text
            print(f"    {key}: {text[:160]}", flush=True)

    text = src.wait_settled(sid, cfg.t_scan, DONE_SCAN, tick)
    src.open(sid)
    it.shot(page, f"{key} after scan", full_page=True)
    it.require(f"{key}: scan and enrichment finished", any(d in text for d in DONE_SCAN), text[:300])
    tables = src.table_names(sid)
    it.check(f"{key}: tables discovered", len(tables) >= 1, tables)
    details = []
    for t in tables[:6]:
        d = src.table_detail(sid, t)
        it.shot(page, f"{key} table {t.split('.')[-1]}", full_page=True)
        it.save_text(f"{key}-table-{len(details) + 1}.txt", d.pop("text"))
        details.append(d)
    it.observe(f"{key}: table metadata after enrichment", details)
    generated = [
        d["table"] for d in details if "AI-generated" in d["description_source"] and len(d["description"]) > 20
    ]
    it.check(
        f"{key}: AI enrichment wrote a business description (description source 'AI-generated')",
        bool(generated),
        generated or [(d["table"], d["description_source"]) for d in details],
    )
    it.check(f"{key}: AI enrichment added synonyms", any(d["synonyms"] not in ("", "—") for d in details))
    outcome = src.approve_source(sid)
    if outcome != "approved":
        it.observe(f"{key}: approve not clicked", f"{outcome}: the detail page shows the source as Approved")
    text = src.wait_settled(sid, 600, ("Approved",))
    it.check(f"{key}: source approved", "Approved" in text, text[:200])
    src.open(sid)
    it.shot(page, f"{key} approved")


def item4_scan(it: Item, cfg, page, state: State) -> None:
    ns = state.get("ns") or skip("no namespace from item 3")
    scan_glue(it, cfg, page, state, ns, cfg.glue_database)
    scan_jdbc(it, cfg, page, state, ns)


# ------------------------------------------------------------------ item 5
def induce(it: Item, cfg, page, state: State, ns: dict, strategy: str, source_keys: list[str], label: str) -> bool:
    names = [state.get(f"{ns['id']}:{k}")["name"] for k in source_keys if state.get(f"{ns['id']}:{k}")]
    if not names:
        it.incomplete(f"{label}: no registered source to induce from")
        return False
    done_key = f"{ns['id']}:induction:{label}"
    done = state.get(done_key)
    if done:
        # The acceptance is not repeated, but what the earlier attempt found is judged again:
        # a rerun must not pass on a proposal whose class check had failed.
        done = done if isinstance(done, dict) else {"href": done}
        it.observe(f"{label}: proposal accepted by an earlier attempt of this run", done)
        # The class check is made on the proposal itself, read again: it does not depend on what
        # an earlier attempt happened to store.
        text = ui.Ontology(page, ns["id"]).open_proposal(done["href"])
        it.shot(page, f"{label} accepted proposal, read again", full_page=True)
        it.save_text(f"{label}-proposal.txt", text)
        classes, check = judge.proposal_lists_classes(label, text)
        it.check(*check)
        state.set(done_key, {"href": done["href"], "classes": classes})
        return True
    onto = ui.Ontology(page, ns["id"])
    known = {r["href"] for r in onto.proposals()}
    onto.start_induction(strategy, names, on_modal=lambda p: it.shot(p, f"{label} induction dialog"))
    it.check(f"{label}: induction started", True, {"strategy": strategy, "sources": names})
    seen = {}

    def tick(_rows, body):
        t = body[:120]
        if t != seen.get("t"):
            seen["t"] = t
            print(f"    {label}: {t}", flush=True)

    prop = onto.wait_proposal(cfg.t_induction, known, tick)
    it.shot(page, f"{label} proposals list")
    it.require(
        f"{label}: induction produced a proposal",
        bool(prop.get("href")) and "fail" not in prop["text"].lower(),
        prop["text"][:300],
    )
    text = onto.open_proposal(prop["href"])
    it.shot(page, f"{label} proposal review", full_page=True)
    it.save_text(f"{label}-proposal.txt", text)
    classes, check = judge.proposal_lists_classes(label, text)
    it.check(*check)
    outcome = onto.accept(on_dialog=lambda p: it.shot(p, f"{label} accept dialog"))
    it.shot(page, f"{label} proposal accepted")
    it.check(f"{label}: proposal accepted in the console", outcome == "accepted", outcome)
    if outcome == "accepted":
        state.set(done_key, {"href": prop["href"], "classes": classes})
    return outcome == "accepted"


def item5_model(it: Item, cfg, page, state: State) -> None:
    ns = state.get("ns") or skip("no namespace from item 3")
    ok = induce(it, cfg, page, state, ns, "Table to Ontology", ["glue", "jdbc"], "structured")
    if ok:
        done = state.get(f"{ns['id']}:induction:structured")
        classes = (done.get("classes") if isinstance(done, dict) else None) or []
        text = ui.Ontology(page, ns["id"]).explorer_text()
        it.shot(page, "ontology explorer", full_page=True)
        it.save_text("explorer.txt", text)  # kept so that the class check can be replayed
        it.check(*judge.explorer_names_classes(classes, text))


# ------------------------------------------------------------------ item 8
def ingest_documents(it: Item, cfg, page, state: State, ns: dict, docs_dir: Path, key: str = "docs") -> str | None:
    files = sorted(p for p in docs_dir.iterdir() if p.suffix in (".md", ".txt", ".pdf", ".docx"))
    if not files:
        it.incomplete(f"no documents in {docs_dir}")
        return None
    src = ui.Sources(page, ns["id"])
    name = cfg.name(key)
    existing = state.get(f"{ns['id']}:{key}")
    if existing:
        sid = existing["id"]
        it.observe(f"{key}: source registered by an earlier attempt of this run is reused", sid)
    else:
        tmp = None
        if cfg.docs_ascii_names:
            tmp = Path(tempfile.mkdtemp(prefix="e2e-docs-"))
            files = [Path(shutil.copy(f, tmp / f"doc-{i + 1}{f.suffix}")) for i, f in enumerate(files)]
        try:
            src.fill_documents(name, files)
            it.shot(page, f"{key} upload form")
            src.to_review()
            it.shot(page, f"{key} review step")
            sid = src.submit(name)
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
        state.set(f"{ns['id']}:{key}", {"id": sid, "name": name})
        it.check(f"{key}: {len(files)} documents uploaded and source created", True, [f.name for f in files])
    last = {}

    def tick(text):
        if text != last.get("t"):
            last["t"] = text
            print(f"    {key}: {text[:160]}", flush=True)

    text = src.wait_settled(sid, cfg.t_docs, DONE_DOCS, tick)
    src.open(sid)
    page.wait_for_timeout(3000)
    stats = page.locator("main").inner_text()
    it.shot(page, f"{key} ingestion statistics", full_page=True)
    it.save_text(f"{key}-source.txt", stats)
    it.check(
        f"{key}: preprocessing and extraction finished",
        any(d in text for d in DONE_DOCS) and "fail" not in text.lower(),
        text[:300],
    )
    return sid


def ask_questions(it: Item, cfg, page, ns: dict, datasets: list[str], lang: str | None = None) -> list[dict]:
    """Asks every question of the given datasets; returns one record per question."""
    spec = ui.load_questions(QUESTIONS)
    pg = ui.Playground(page)
    pg.open_for(ns["name"])
    records = []
    for q in spec["questions"]:
        if q["dataset"] not in datasets or (lang and q["lang"] != lang):
            continue
        pg.new_chat()
        rec = {
            "id": q["id"],
            "dataset": q["dataset"],
            "question": q["question"],
            "expect_tier": q["expect_tier"],
            "observation_only": q.get("observation_only", False),
        }
        try:
            res = pg.ask(q["question"], cfg.t_answer, ns["name"], ns["id"])
            verdict = ui.check_answer(q, res["answer"])
            tier = res.get("tier")
            rec.update(
                answer=res["answer"][:3000],
                tier=tier,
                tier_label=res.get("tier_label"),
                rationale=res.get("rationale"),
                execution_plan=res.get("execution_plan", "")[:6000],
                response=res.get("response"),
                correct=verdict["ok"],
                missing=verdict,
                tier_ok=tier is not None and int(float(tier)) in q["expect_tier"],
            )
        except Exception as e:
            rec.update(error=f"{type(e).__name__}: {e}", correct=False, tier_ok=False)
        it.shot(page, f"question {q['id']}", full_page=True)
        print(f"    {q['id']}: {rec.get('tier_label')} correct={rec.get('correct')} {rec.get('error', '')}", flush=True)
        records.append(rec)
    it.save_json("answers.json", records)
    return records


def define_metrics(it: Item, cfg, page, state: State, ns: dict, pairs: list[tuple[str, str]]) -> None:
    """Creates the metrics of questions.json for the datasets present, so that the Tier 1
    questions can hit. pairs: (state key of the source, dataset). A metric that cannot be
    created is an observation: Tier 2 still satisfies the acceptance item."""
    spec = ui.load_questions(QUESTIONS)
    mt = ui.Metrics(page, ns["id"])
    for key, dataset in pairs:
        src = state.get(f"{ns['id']}:{key}")
        for m in [m for m in spec["metrics"] if m["dataset"] == dataset]:
            if not src:
                continue
            done_key = f"{ns['id']}:metric:{m['name']}"
            if state.get(done_key):
                continue
            ascii_names = dataset == "glue-zh" and cfg.zh_names == "ascii"
            table = m.get("table_ascii") if ascii_names else m["table"]
            expression = m.get("expression_ascii") if ascii_names else m["expression"]
            dialect = m.get("dialect", "TRINO")
            try:
                used = mt.create(
                    m,
                    src["name"],
                    table,
                    expression,
                    dialect,
                    on_form=lambda p, n=m["name"]: it.shot(p, f"metric {n} form", full_page=True),
                )
                state.set(done_key, used)
                it.observe(f"metric {m['name']} created", {"dialect": used, "expression": expression})
            except Exception as e:
                it.shot(page, f"metric {m['name']} not created", full_page=True)
                it.observe(
                    f"metric {m['name']} NOT created (its Tier 1 question will fall through to Tier 2)",
                    f"{type(e).__name__}: {e}"[:500],
                )


def check_trace_history(it: Item, cfg, page, ns: dict, records: list[dict]) -> None:
    """The questions just asked are in the deployment's query trace history (items 6 and 12).

    Asked by the administrator's signed-in page, the way the console's "Query history" page asks.
    A record is written when its query ends, so the list is read again for a short while
    before "not there" is believed."""
    asked = [r["question"] for r in records if not r.get("error")]
    it.observe("runtime-config.json: queryTraceHistoryEnabled", oidc.endpoints(cfg)["query_trace_history_flag"])
    via = oidc.console_endpoints(cfg)
    payload = {"action": "listQueryTraces", "namespace": ns["id"], "limit": 100, "profile": {}}
    end = time.time() + TRACE_HISTORY_WAIT
    while True:
        try:
            call = auth.session_serve_action(page, cfg, via["serve"], payload)
        except Exception as e:  # noqa: BLE001 - no answer is an answer the check must see
            call = {"http_status": None, "answer": None, "text": f"{type(e).__name__}: {e}"[:300]}
        checks, facts = judge.trace_history_listing(call, asked)
        if all(ok for _name, ok, _detail in checks) or time.time() >= end:
            break
        page.wait_for_timeout(5000)
    it.save_json("query-trace-history.json", call)
    for check in checks:
        it.check(*check)
    it.highlight("query trace history", f"{facts['found']} of {facts['asked']} questions of this item found")


def _good(records: list[dict], dataset: str, tiers: tuple[int, ...]) -> list[str]:
    return [
        r["id"]
        for r in records
        if r["dataset"] == dataset and r.get("correct") and r.get("tier") is not None and int(float(r["tier"])) in tiers
    ]


def item8_documents(it: Item, cfg, page, state: State) -> None:
    ns = state.get("ns") or skip("no namespace from item 3")
    if not ingest_documents(it, cfg, page, state, ns, cfg.docs_dir):
        return
    induce(it, cfg, page, state, ns, "Unstructured (Lexical Graph)", ["docs"], "documents")
    records = ask_questions(it, cfg, page, ns, ["docs-en"])
    good = _good(records, "docs-en", (3,))
    it.check(
        "an uploaded document is found by Tier 3 retrieval with a correct answer",
        bool(good),
        good or [(r["id"], r.get("tier"), r.get("missing")) for r in records],
    )


# ------------------------------------------------------------------ item 6
def item6_playground(it: Item, cfg, page, state: State) -> None:
    ns = state.get("ns") or skip("no namespace from item 3")
    have = [k for k in ("glue", "jdbc", "docs") if state.get(f"{ns['id']}:{k}")]
    datasets = [d for k, d in (("glue", "glue-en"), ("jdbc", "jdbc-postgres"), ("docs", "docs-en")) if k in have]
    if not datasets:
        skip("no source registered in this run")
    define_metrics(it, cfg, page, state, ns, [("glue", "glue-en"), ("jdbc", "jdbc-postgres")])
    records = ask_questions(it, cfg, page, ns, datasets)
    answered = [r for r in records if not r.get("error")]
    it.check("the Playground answers", bool(answered), f"{len(answered)} of {len(records)} questions answered")
    for key, dataset, label in (("glue", "glue-en", "Glue"), ("jdbc", "jdbc-postgres", "JDBC")):
        if key in have:
            good = _good(records, dataset, (1, 2))
            it.check(
                f"structured query (Tier 1 or 2) on the {label} source succeeds with the right figures",
                bool(good),
                good
                or [
                    (r["id"], r.get("tier"), r.get("missing"), r.get("error"))
                    for r in records
                    if r["dataset"] == dataset
                ],
            )
        else:
            it.incomplete(f"{label} source not registered in this run: its structured query was not asked")
    if "docs" in have:
        good = _good(records, "docs-en", (3,))
        it.check(
            "one Tier 3 retrieval answer is correct",
            bool(good),
            good or [(r["id"], r.get("tier"), r.get("missing")) for r in records if r["dataset"] == "docs-en"],
        )
    else:
        it.incomplete("no document source in this run: the Tier 3 question was not asked")
    check_trace_history(it, cfg, page, ns, records)
    it.observe("tiers used", {r["id"]: r.get("tier_label") or r.get("tier") for r in records})
    t1 = [r["id"] for r in records if r.get("tier") is not None and int(float(r["tier"])) == 1 and r.get("correct")]
    it.observe("questions answered through Tier 1 (metric)", t1)
    # Not a pass condition (Tier 1 or 2 satisfies the item; a new metric is served only after
    # the runtime's metric cache refreshes), but it must be visible which one it was.
    it.highlight("Tier 1 hit", f"yes ({', '.join(t1)})" if t1 else "no")
    it.highlight(
        "pass rule",
        "one correct Tier 1 or Tier 2 answer per source and one correct Tier 3 answer; "
        f"correct: {sum(1 for r in records if r.get('correct'))} of {len(records)} questions",
    )


# ------------------------------------------------------------------ item 7
def item7_mcp(it: Item, cfg, new_context, state: State) -> None:
    ns = state.get("ns") or skip("no namespace from item 3")
    if not (cfg.admin_user and cfg.admin_password):
        skip("E2E_ADMIN_USER / E2E_ADMIN_PASSWORD not set")
    ep = oidc.endpoints(cfg)
    it.observe("MCP endpoint", ep["mcp"])
    if not ep["mcp_client_id"]:
        skip(
            "the external MCP client's id is not known "
            "(the runner reads it from the deployment; else E2E_MCP_CLIENT_ID)"
        )
    it.observe("MCP client", ep["mcp_client_id"])
    tokens = oidc.pkce_login(
        new_context, cfg, ep["issuer"], ep["mcp_client_id"], cfg.admin_user, cfg.admin_password, cfg.admin_new_password
    )
    auth.settle_admin_password(cfg, tokens.get("password_changed", False))
    token = tokens.get("id_token") or tokens.get("access_token")
    it.require("external client obtained a token (authorization code + PKCE, loopback redirect)", bool(token))
    for t in (tokens.get("id_token"), tokens.get("access_token"), tokens.get("refresh_token")):
        it.masker.add(t)
    it.observe("token claims", oidc.safe_claims(token))
    query_spec = next(q for q in ui.load_questions(QUESTIONS)["questions"] if q["id"] == MCP_QUERY_QUESTION)
    argv = [
        sys.executable,
        str(ROOT / "items" / "mcp_client.py"),
        "--url",
        ep["mcp"],
        "--namespace-id",
        ns["id"],
        "--call",
        "describe_schema",
        "--call",
        "list_metrics",
        "--call",
        "query:" + query_spec["question"],
        "--max-text",
        "0",  # the whole answer: it is judged below, and only cut for a person reading a terminal
    ]
    if cfg.tls == "ca":
        argv += ["--ca-file", cfg.ca_file]
    elif cfg.tls == "ignore" and ep["mcp"].startswith(cfg.base_url):
        argv += ["--insecure"]
    env = {**os.environ, "E2E_MCP_TOKEN": token}
    r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=900)
    try:
        out = json.loads(r.stdout)
    except ValueError:
        out = {"error": (r.stderr or r.stdout)[-500:]}
    # Kept in full (masked), so that the judgement can be replayed on exactly what was judged.
    it.save_json("mcp-client-output.json", out)
    it.require("client connected and initialized", "server" in out, out.get("error", out.get("server")))
    it.check("tools listed", len(out.get("tools", [])) >= 1, [t["name"] for t in out.get("tools", [])])
    calls = out.get("calls", [])
    # A call counts only when its content was read: "the server did not flag an error" is
    # also true of an empty or a refusing answer. The whole answer is judged.
    judged = {c["tool"]: judge.mcp_call_content(c, query_spec) for c in calls}
    check, notes = judge.mcp_item(judged)
    it.check(*check)
    for key, value in notes.items():
        if value:
            it.highlight(key, value)
    it.observe("tool calls", [(c["tool"], "error" if c.get("is_error") else "ok", c.get("seconds")) for c in calls])
    it.observe("Mcp-Session-Id returned by the server", out.get("mcp_session_id_received"))
    it.observe("http exchanges", out.get("http"))
    try:  # MCP allows the server to refuse GET with 405 (entry.md, check 12)
        g = httpx.get(
            ep["mcp"],
            headers={"Authorization": f"Bearer {token}", "Accept": "text/event-stream"},
            verify=tls.httpx_verify(cfg) if ep["mcp"].startswith(cfg.base_url) else True,
            timeout=20,
        )
        it.observe("GET on the MCP endpoint", g.status_code)
    except Exception as e:
        it.observe("GET on the MCP endpoint", f"{type(e).__name__}: {e}")


# ------------------------------------------------------------------ item 9
PROTECTED = ["namespaces", "roles", "grants", "system-health"]


def item9_permissions(it: Item, cfg, page, new_context, state: State) -> None:
    ep = oidc.endpoints(cfg)
    api = ep["api"]
    ns = state.get("ns")
    verify = tls.httpx_verify(cfg) if api.startswith(cfg.base_url) else True
    paths = PROTECTED + ([f"namespaces/{ns['id']}", f"namespaces/{ns['id']}/sources"] if ns else [])
    rows = []
    with httpx.Client(verify=verify, timeout=30) as c:
        for p in paths:
            anon = c.get(api + p).status_code
            bogus = c.get(api + p, headers={"Authorization": "Bearer abc.def.ghi"}).status_code
            rows.append({"path": p, "no_token": anon, "invalid_token": bogus})
        for name, url in (("serve", cfg.base_url + "/agentcore/serve/"), ("mcp", cfg.base_url + "/agentcore/mcp/")):
            r = c.post(url, json={})
            rows.append(
                {
                    "path": f"POST /agentcore/{name}/",
                    "no_token": r.status_code,
                    "invalid_token": c.post(url, json={}, headers={"Authorization": "Bearer abc.def.ghi"}).status_code,
                }
            )
        for p in ("/idp/admin/", "/idp/realms/master/"):
            rows.append(
                {
                    "path": "GET " + p,
                    "no_token": c.get(cfg.base_url + p).status_code,
                    "invalid_token": None,
                    "expect": 404,
                }
            )
        if cfg.console_url:
            # The same API as the data pages reach it: through the console's address.
            via = oidc.console_endpoints(cfg)
            for label, url, send in (
                ("GET namespaces through the console's address", via["api"] + "namespaces", c.get),
                ("POST serve through the console's address", via["serve"], lambda u, **kw: c.post(u, json={}, **kw)),
            ):
                bogus = send(url, headers={"Authorization": "Bearer abc.def.ghi"}).status_code
                rows.append({"path": label, "no_token": send(url).status_code, "invalid_token": bogus})
    it.save_json("unauthenticated-requests.json", rows)
    bad = [
        r
        for r in rows
        if r.get("expect") is None and not (r["no_token"] in (401, 403) and r["invalid_token"] in (401, 403))
    ]
    it.check("API calls without a valid token are refused (401/403)", not bad, bad or f"{len(rows)} requests refused")
    wrong404 = [r for r in rows if r.get("expect") == 404 and r["no_token"] != 404]
    it.check("identity-provider admin paths are not reachable through the entry (404)", not wrong404, wrong404)

    # What the product says about its own health is judged, not just stored: as the
    # administrator, the health route must report ok for the whole and for every component.
    via = oidc.console_endpoints(cfg)
    answered = auth.session_request(page, cfg, "GET", via["api"] + "system-health")
    if it.check(
        "the health request reaches COA through the administrator's console session",
        answered["http_status"] not in (401, 403),
        {"status": answered["http_status"], "answer": answered["text"][:200]},
    ):
        health = answered["json"] if answered["json"] is not None else {"unreadable answer": answered["text"][:300]}
        it.save_json("system-health.json", {"status_code": answered["http_status"], "answer": health})
        check, not_judged = judge.health_check(answered["http_status"], health)
        it.check(*check)
        if not_judged:
            it.observe("system-health fields that are not status values (recorded, not judged)", not_judged)
    # What only a page of the console can do: a request that changes something carries the data
    # pages' header, which a page of another site cannot add. Asked with a read, so that a
    # console that does not refuse it changes nothing.
    unmarked = auth.session_request(
        page, cfg, "POST", via["serve"], {"action": "listQueryTraces", "namespace": "-", "profile": {}}, marked=False
    )
    it.check(
        "a request with the session but without the data pages' header is refused by the console (403)",
        unmarked["http_status"] == 403,
        {"status": unmarked["http_status"], "answer": unmarked["text"][:200]},
    )

    if not (cfg.viewer_user and cfg.viewer_password):
        it.incomplete("non-admin part not run: E2E_VIEWER_USER / E2E_VIEWER_PASSWORD not set")
        return
    ctx = new_context()
    try:
        vp = ctx.new_page()
        done = auth.sign_in_approved(
            vp, cfg, cfg.viewer_user, cfg.viewer_password, cfg.viewer_new_password, cfg.viewer_user
        )
        it.check("non-admin user can sign in to the console", True)
        it.observe("non-admin: console account approved by the built-in administrator in this run", done["approved"])
        it.check("the non-admin's browser holds no token either", not auth.tokens_in_browser(vp))
        # "Does not see the namespace" must rest on a list that has loaded: the API request that
        # feeds the page is awaited (a refusal is a valid answer here), and what it answered is kept.
        answered = ui.goto_listing(
            vp, "/namespaces", r"/namespaces/?$", "namespace list (non-admin)", items_key="namespaces", refusal_ok=True
        )
        it.observe("non-admin: API request feeding the namespace list", answered)
        refused = answered["seen"] and answered["status"] in (401, 403, 404) and not answered["data_answer"]
        if refused:
            it.observe("non-admin: the namespace list request was refused", answered["status"])
            vp.wait_for_timeout(2000)
        else:
            if not answered["seen"]:
                it.incomplete(
                    "non-admin namespace list: no API request feeding the list was seen; "
                    "the page was read after the long stable period only"
                )
            ui.wait_table_loaded(
                vp,
                vp.get_by_role("grid", name="Namespaces").or_(vp.get_by_role("table", name="Namespaces")),
                what="namespace list (non-admin)",
                listing=answered,
                expected=lambda: ui.shown_count(vp, "Namespaces"),
            )
        listing = ui.page_text(vp)  # a refused list is drawn without the page's main region
        it.shot(vp, "non-admin namespaces page", full_page=True)
        it.observe("non-admin namespaces page text", listing[:400])
        if ns:
            it.check(
                "non-admin does not see the admin's namespace in the list", ns["name"] not in listing, listing[:300]
            )
            # Opening the namespace by its address: "no data" needs evidence of a refusal — the
            # API's answer to the request the page makes, or the page's own denied state. A page
            # that merely has not rendered the source's name proves nothing.
            opened = ui.goto_listing(
                vp,
                f"/namespaces/{ns['id']}/sources",
                rf"/namespaces/{ns['id']}(/sources)?/?$",
                "namespace opened by address (non-admin)",
                items_key="items",
                refusal_ok=True,
                timeout=20_000,
            )
            with contextlib.suppress(Exception):  # let the page's own requests finish before reading
                vp.wait_for_load_state("networkidle", timeout=30_000)
            vp.wait_for_timeout(2000)
            body = vp.locator("body").inner_text()
            it.shot(vp, "non-admin opens a namespace by address", full_page=True)
            names = [
                s_["name"]
                for s_ in (state.get(f"{ns['id']}:{k}") for k in ("glue", "jdbc", "docs"))
                if s_ and s_.get("name")
            ]
            it.check(*judge.opened_by_address(opened, body, names))
        else:
            it.incomplete("no namespace in this run: namespace visibility for the non-admin not checked")
        for path, label in (("/identity", "Identity"), ("/system-health", "System Health")):
            vp.goto(path)
            vp.wait_for_timeout(4000)
            it.shot(vp, f"non-admin {label} page", full_page=True)
            it.observe(f"non-admin {label} page text", ui.page_text(vp)[:400])
        # A valid CreateNamespace body (name and owner are required): the answer must be a
        # refusal of the caller, not of the request. Only 403 counts.
        probe = {
            "name": f"e2e-viewer-probe-{cfg.run_id}"[:64].rstrip("-"),
            "displayName": f"e2e viewer probe {cfg.run_id}",
            "owner": cfg.viewer_user,
            "language": "en",
        }

        def call(method: str, path: str, body: dict | None = None) -> dict:
            return auth.session_request(vp, cfg, method, via["api"] + path, body)

        lst = call("GET", "namespaces")
        res = {"GET namespaces": lst["http_status"]}
        if lst["http_status"] != 200:
            res["GET namespaces answer"] = lst["text"][:300]  # who refused, and in what words
        if ns:
            res["namespace listed"] = ns["id"] in lst["text"]
            res["GET namespaces/{id}"] = call("GET", f"namespaces/{ns['id']}")["http_status"]
            res["GET namespaces/{id}/sources"] = call("GET", f"namespaces/{ns['id']}/sources")["http_status"]
        created = call("POST", "namespaces", probe)
        res["POST namespaces (create, valid body)"] = created["http_status"]
        if 200 <= created["http_status"] < 300:
            # The defect this check exists for. Remove what the probe created, and say so.
            with contextlib.suppress(Exception):
                new_id = ((created["json"] or {}).get("namespace") or {}).get("namespaceId")
                res["probe namespace created"] = new_id
                res["probe archive"] = call("PATCH", f"namespaces/{new_id}/status", {"status": "ARCHIVED"})[
                    "http_status"
                ]
                res["probe delete"] = call("DELETE", f"namespaces/{new_id}")["http_status"]
        elif created["http_status"] != 403:
            res["POST namespaces answer"] = created["text"][:300]
        res["GET roles"] = call("GET", "roles")["http_status"]
        res["GET grants"] = call("GET", "grants")["http_status"]
        it.save_json("non-admin-api.json", res)
        # The query trace history holds every question asked in the administrator's namespace.
        if ns:
            payload = {"action": "listQueryTraces", "namespace": ns["id"], "limit": 100, "profile": {}}
            try:
                asked = auth.session_serve_action(vp, cfg, via["serve"], payload)
            except Exception as e:  # noqa: BLE001 - no answer is not a refusal
                asked = {"http_status": None, "answer": None, "text": f"{type(e).__name__}: {e}"[:300]}
            it.save_json("non-admin-query-trace-history.json", asked)
            it.check(*judge.trace_history_refused(asked))
        # A session the console's back end did not vouch for answers 401 before COA is asked:
        # then the checks below say nothing about COA, which is a failed check, not a skip.
        for name, ok, detail in judge.non_admin_api(judge.reached_coa(lst["http_status"], lst["json"]), res, bool(ns)):
            it.check(name, ok, detail)
    finally:
        ctx.close()


# ------------------------------------------------------------------ item 12
def item12_zh(it: Item, cfg, page, state: State, bind=None) -> None:
    """``bind(it, ns)`` is the runner's step between "the namespace exists" and "its Glue source
    is registered": it lets the namespace catalog the Chinese database (the database's tag)."""
    lang = "zh"
    ns = item3_namespace(it, cfg, page, state, key="ns_zh", language=lang)
    if bind:
        bind(it, ns)
    it.observe("table definitions used for the Chinese dataset", cfg.zh_names)
    scan_glue(it, cfg, page, state, ns, cfg.zh_glue_database, key="glue")
    ingest_documents(it, cfg, page, state, ns, cfg.zh_docs_dir, key="docs")
    induce(it, cfg, page, state, ns, "Table to Ontology", ["glue"], "structured")
    induce(it, cfg, page, state, ns, "Unstructured (Lexical Graph)", ["docs"], "documents")
    have = [k for k in ("glue", "docs") if state.get(f"{ns['id']}:{k}")]
    datasets = [d for k, d in (("glue", "glue-zh"), ("docs", "docs-zh")) if k in have]
    if not datasets:
        it.incomplete("no Chinese source registered: no question asked")
        return
    define_metrics(it, cfg, page, state, ns, [("glue", "glue-zh")])
    records = ask_questions(it, cfg, page, ns, datasets, lang="zh")
    check_trace_history(it, cfg, page, ns, records)
    required = [r for r in records if not r["observation_only"]]
    usable = [r["id"] for r in required if r.get("correct")]
    it.check(
        "Chinese questions get usable answers",
        len(usable) >= max(1, len(required) // 2),
        {"correct": usable, "asked": [r["id"] for r in required]},
    )
    it.highlight(
        "pass rule",
        f"at least half of the required Chinese questions correct; correct: {len(usable)} of {len(required)}",
    )
    # The three known weak points are recorded, not judged.
    t1 = [r for r in records if r["id"].startswith("g-zh-t1")]
    hit = [r["id"] for r in t1 if r.get("tier") is not None and int(float(r["tier"])) == 1 and r.get("correct")]
    it.highlight("Tier 1 hit", f"yes ({', '.join(hit)})" if hit else "no")
    it.observe(
        "weak point 1 — metric (Tier 1) hit for Chinese questions",
        [(r["id"], r.get("tier"), r.get("correct")) for r in t1]
        or "no metric question asked (define the metric first)",
    )
    it.observe(
        "weak point 2 — retrieval mismatches",
        [
            (r["id"], (r.get("response") or {}).get("sources"), r.get("correct"))
            for r in records
            if r["dataset"] == "docs-zh"
        ],
    )
    latin = {r["id"]: sorted(set(re.findall(r"[A-Za-z][A-Za-z ]{3,}", r.get("answer", ""))))[:15] for r in records}
    it.observe("weak point 3 — fixed English text inside generated Chinese content", latin)
