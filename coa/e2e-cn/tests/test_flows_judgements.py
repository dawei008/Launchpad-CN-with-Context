"""Flows of items/flows.py that can be driven without a browser: item 3 on a stand-in console."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from items import flows


# ------------------------------------------------------------------ item 3: a rerun cannot launder a failure
class _FakePage:
    def __init__(self, detail):
        self.detail = detail

    def locator(self, _sel):
        return self

    def inner_text(self):
        return self.detail

    def evaluate(self, *_a, **_k):
        return 0

    def screenshot(self, **_k):
        raise RuntimeError("no screenshots in this test")

    def wait_for_timeout(self, _ms):
        pass


def _item3(tmp_path, monkeypatch, detail, created=True):
    """Runs item 3 against a console that shows `detail` on the namespace's page."""
    from types import SimpleNamespace

    from lib.evidence import Item, Masker, State

    cfg = SimpleNamespace(
        run_id="t", evidence_dir=tmp_path / "t", base_url="https://x", login="keycloak", tls="ca", ns_language="en",
        name=lambda suffix: f"e2e-t-{suffix}",
    )  # fmt: skip
    calls = []

    class FakeNamespaces:
        def __init__(self, page):
            pass

        def language_options(self):
            return ["English (en)", "Chinese (zh)"]

        def create(self, name, language, on_form=None):
            calls.append("create")

        def open(self, name):
            return "11111111-1111-1111-1111-111111111111"

        def status(self, name):
            return f"{name} Active" if created else ""

    monkeypatch.setattr(flows.ui, "Namespaces", FakeNamespaces)
    state = State(cfg)
    with Item(cfg, 3, "Create a namespace", Masker([])) as it:
        flows.item3_namespace(it, cfg, _FakePage(detail), state)
    return it, state, calls


GOOD = "e2e-t-ns\nStatus\nActive\nLanguage\nEnglish (en)\nNamespace ID"


def test_first_attempt_that_fails_its_checks_does_not_hand_the_namespace_on(tmp_path, monkeypatch):
    it, state, calls = _item3(tmp_path, monkeypatch, "e2e-t-ns\nStatus\nCreating\nLanguage\nEnglish (en)")
    assert it.status == "fail" and calls == ["create"]
    assert state.get("ns") is None and state.get("ns_created")["name"] == "e2e-t-ns"  # known for clean-up only


def test_rerun_judges_status_and_language_again(tmp_path, monkeypatch):
    _item3(tmp_path, monkeypatch, "e2e-t-ns\nStatus\nCreating\nLanguage\nEnglish (en)")
    it, state, calls = _item3(tmp_path, monkeypatch, "e2e-t-ns\nStatus\nCreate failed\nLanguage\nEnglish (en)")
    assert it.status == "fail" and calls == [] and state.get("ns") is None  # not created twice, not passed
    it, state, _ = _item3(tmp_path, monkeypatch, "e2e-t-ns\nStatus\nActive\nLanguage\nJapanese (ja)")
    assert it.status == "fail" and state.get("ns") is None
    it, state, _ = _item3(tmp_path, monkeypatch, GOOD)
    assert it.status == "pass" and it.attempt == 4 and state.get("ns")["id"].startswith("1111")


def test_clean_first_attempt_passes(tmp_path, monkeypatch):
    it, state, calls = _item3(tmp_path, monkeypatch, GOOD)
    assert it.status == "pass" and calls == ["create"] and state.get("ns")["language"] == "en"


# ------------------------------------------------------------------ item 5: a rerun reads the proposal again
def _induce_rerun(tmp_path, monkeypatch, proposal_text, stored):
    from types import SimpleNamespace

    from lib.evidence import Item, Masker, State

    cfg = SimpleNamespace(
        run_id="t", evidence_dir=tmp_path / "t", base_url="https://x", login="keycloak", tls="ca", ns_language="en",
        name=lambda suffix: f"e2e-t-{suffix}",
    )  # fmt: skip
    opened = []

    class FakeOntology:
        def __init__(self, page, ns_id):
            pass

        def open_proposal(self, href):
            opened.append(href)
            return proposal_text

    monkeypatch.setattr(flows.ui, "Ontology", FakeOntology)
    ns = {"id": "ns1", "name": "e2e-t-ns"}
    state = State(cfg)
    state.set("ns1:glue", {"id": "s1", "name": "e2e-t-glue"})
    state.set("ns1:induction:structured", stored)
    with Item(cfg, 5, "Model", Masker([])) as it:
        flows.induce(it, cfg, _FakePage(""), state, ns, "Table to Ontology", ["glue"], "structured")
    return it, state, opened


PROPOSAL_OK = (
    "Proposed classes (1 classes)\nClass\nOrigin\nRelationships\nAttributes\nMatches\norders\nNovel\n2\n5\n0\n"
)


def test_item5_rerun_judges_the_proposal_again(tmp_path, monkeypatch):
    it, state, opened = _induce_rerun(tmp_path, monkeypatch, PROPOSAL_OK, {"href": "/p/1", "classes": ["stale"]})
    assert it.status == "pass" and opened == ["/p/1"]
    assert state.get("ns1:induction:structured") == {"href": "/p/1", "classes": ["orders"]}


def test_item5_rerun_fails_when_the_proposal_lists_no_class(tmp_path, monkeypatch):
    it, _state, _opened = _induce_rerun(tmp_path, monkeypatch, "Proposed classes (0 classes)", {"href": "/p/1"})
    assert it.status == "fail"


def test_item5_rerun_on_a_state_that_stores_only_the_proposals_address(tmp_path, monkeypatch):
    """A run directory that stores only the proposal's address: the classes are read from
    the proposal, the item is not left not-run."""
    it, state, _ = _induce_rerun(tmp_path, monkeypatch, PROPOSAL_OK, "/p/1")
    assert it.status == "pass" and state.get("ns1:induction:structured")["classes"] == ["orders"]


# ------------------------------------------------------------------ items 6 and 12: the query trace history is judged
def _answered(tmp_path, monkeypatch, number, found, late=0):
    """Runs the real item 6 or 12 with its console parts stood in: every question is answered
    correctly, and the deployment's query trace history holds `found` of them — from its
    first reading, or only after `late` readings that came back empty."""
    from types import SimpleNamespace

    from lib.evidence import Item, Masker, State

    cfg = SimpleNamespace(
        run_id="t", evidence_dir=tmp_path / "t", base_url="https://x", login="keycloak", tls="ca", ns_language="en",
        name=lambda suffix: f"e2e-t-{suffix}", zh_names="ascii", zh_glue_database="db_zh", zh_docs_dir=tmp_path,
    )  # fmt: skip
    ns = {"name": "e2e-t-ns", "id": "11111111-1111-1111-1111-111111111111", "language": "en"}
    state = State(cfg)
    asked, readings = [], []

    def ask_questions(_it, _cfg, _page, _ns, datasets, lang=None):
        tier = {"glue-en": 2, "jdbc-postgres": 2, "docs-en": 3, "glue-zh": 2, "docs-zh": 3}
        records = [
            {"id": f"{d}-1", "dataset": d, "question": f"question about {d}", "correct": True, "tier": tier[d]}
            | {"observation_only": False, "answer": "42"}
            for d in datasets
        ]
        asked.extend(r["question"] for r in records)
        return records

    def serve_action(_page, _cfg, endpoint, payload):
        assert (endpoint, payload["action"]) == ("https://x/api/coa/agentcore/serve/", "listQueryTraces")
        assert payload["namespace"] == ns["id"]
        readings.append(1)
        items = [{"question": q} for q in asked[:found]] if len(readings) > late else []
        return {"http_status": 200, "answer": {"items": items, "scope": "namespace", "statusCode": 200}, "text": ""}

    monkeypatch.setattr(flows, "ask_questions", ask_questions)
    monkeypatch.setattr(flows, "define_metrics", lambda *_a, **_k: None)
    monkeypatch.setattr(flows, "item3_namespace", lambda *_a, **_k: ns)
    monkeypatch.setattr(flows, "scan_glue", lambda *_a, **_k: "s")
    monkeypatch.setattr(flows, "ingest_documents", lambda *_a, **_k: "s")
    monkeypatch.setattr(flows, "induce", lambda *_a, **_k: True)
    monkeypatch.setattr(flows, "TRACE_HISTORY_WAIT", 30 if late else 0)
    endpoints = {"serve": "https://x/agentcore/serve/", "query_trace_history_flag": True}
    monkeypatch.setattr(flows.oidc, "endpoints", lambda _cfg: endpoints)
    monkeypatch.setattr(flows.auth, "session_serve_action", serve_action)
    monkeypatch.setattr(flows.oidc, "console_endpoints", lambda _cfg: {"serve": "https://x/api/coa/agentcore/serve/"})
    state.set("ns", ns)
    for kind in ("glue", "jdbc", "docs"):
        state.set(f"{ns['id']}:{kind}", {"id": kind, "name": f"e2e-t-{kind}"})
    bound = []
    with Item(cfg, number, f"item {number}", Masker([])) as it:
        if number == 6:
            flows.item6_playground(it, cfg, _FakePage(""), state)
        else:
            flows.item12_zh(it, cfg, _FakePage(""), state, bind=lambda _it, namespace: bound.append(namespace["id"]))
    return it, bound


def test_item_6_passes_when_the_history_holds_what_it_asked(tmp_path, monkeypatch):
    it, _bound = _answered(tmp_path, monkeypatch, 6, found=3)

    assert it.status == "pass", it.reason
    assert it.highlights["query trace history"] == "3 of 3 questions of this item found"


def test_a_record_written_a_moment_after_the_answer_is_waited_for(tmp_path, monkeypatch):
    """A record is filed when its query ends; the first reading right after the answer can miss it."""
    it, _bound = _answered(tmp_path, monkeypatch, 6, found=3, late=2)

    assert it.status == "pass", it.reason


def test_item_6_fails_on_correct_answers_that_left_no_trace(tmp_path, monkeypatch):
    it, _bound = _answered(tmp_path, monkeypatch, 6, found=0)

    assert it.status == "fail"
    assert it.reason == "a question asked in this item is in the query trace history"


def test_item_12_binds_its_namespace_before_the_scan_and_judges_the_history(tmp_path, monkeypatch):
    it, bound = _answered(tmp_path, monkeypatch, 12, found=1)
    assert it.status == "pass", it.reason
    assert bound == ["11111111-1111-1111-1111-111111111111"]

    it, _bound = _answered(tmp_path, monkeypatch, 12, found=0)
    assert it.status == "fail" and "query trace history" in it.reason


def test_item_7_without_a_client_to_sign_in_at_is_not_run_and_says_what_is_missing(tmp_path, monkeypatch):
    """The entry's runtime-config does not name the external MCP client; the runner reads its id
    from the deployment. When nothing gave it, nothing is tried at the realm."""
    from types import SimpleNamespace

    from lib.evidence import Item, Masker, State

    cfg = SimpleNamespace(
        run_id="t", evidence_dir=tmp_path / "t", base_url="https://x", login="keycloak", tls="ca",
        admin_user="admin", admin_password="in-use", admin_new_password=None, mcp_client_id=None, oidc_client_id=None,
        ns_language="en", api_url=None, mcp_url=None, oidc_issuer=None,
    )  # fmt: skip
    state = State(cfg)
    state.set("ns", {"name": "e2e-t-ns", "id": "11111111-1111-1111-1111-111111111111"})
    monkeypatch.setattr(
        flows.oidc, "runtime_config", lambda _cfg: {"clientId": "coa-console", "authority": "https://x/idp"}
    )
    tried = []
    monkeypatch.setattr(flows.oidc, "pkce_login", lambda *a, **k: tried.append(a))

    it = Item(cfg, 7, "MCP", Masker([]), "t")
    with it:
        flows.item7_mcp(it, cfg, None, state)

    assert it.status == "not-run" and "the external MCP client's id is not known" in it.reason
    assert tried == []
    assert flows.oidc.endpoints(cfg)["mcp_client_id"] is None  # and never the entry's clientId
