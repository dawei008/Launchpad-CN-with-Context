"""Embeddings go through the model gateway (the only path: nothing embeds on a built-in
model). One file per seam:

* the embedding guard lets a switch through when the new row serves the SAME model at the same
  dimension (the same upstream model behind another provider row) — no reindex, documents stay;
* the deployer bakes the active embedding row into the Runtime environment and the rendered
  memory library embeds / stamps its extraction messages with it;
* an agent deployed while no embedding model was registered says so instead of embedding.
"""

import io
import json
import types
import urllib.error

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.deployer.environment import runtime_environment
from app.schemas import model_catalog
from app.schemas.agent import AgentSpec, KnowledgeBaseRef, MemoryConfig
from app.services import embedding_backend, embedding_guard
from tests.test_embedding_guard import SUBSTRATE as GUARD_SUBSTRATE
from tests.test_embedding_guard import FakeOS, _factory, _workspace
from tests.test_memory_runtime import MEM_ENV, SPEC, _load
from tests.test_strands_template import _wire_identity

LITELLM_BASE = "https://litellm.example/v1"
TITAN = "amazon.titan-embed-text-v2:0"
DESCRIPTOR = {
    "model_id": f"litellm.{TITAN}", "kind": "openai_compatible", "base_url": LITELLM_BASE,
    "api_model_name": TITAN, "credential_provider": "launchpad-litellm", "dimension": 1024,
    "max_chars": 8000, "provider": "litellm", "catalog_version": 7,
}


@pytest.fixture(autouse=True)
def _reset_catalog():
    yield
    model_catalog.reset()


# ── the embedding guard: same model, same dimension, another endpoint ───────────────────


def _row(**kw):
    return types.SimpleNamespace(**{"model_id": f"litellm.{TITAN}", "api_model_name": TITAN,
                                    "embedding_dimension": 1024, **kw})


def test_the_same_model_behind_another_provider_needs_no_reindex():
    db = SessionLocal()
    try:
        _workspace(db, DEFAULT_WORKSPACE_ID, GUARD_SUBSTRATE)
        busy = FakeOS({"launchpad-t1-*": [{"index": "launchpad-t1-memory", "docs.count": "9"}]})
        factory = _factory(busy)
        assert embedding_guard.guard(db, _row(), factory=factory) is None
        assert busy.calls == []  # compatible vectors: the substrate is not even counted
        # a probed-less row (no dimension recorded) means the core's default dimension
        assert embedding_guard.guard(db, _row(embedding_dimension=None), factory=factory) is None
    finally:
        db.close()


@pytest.mark.parametrize("other", [
    {"api_model_name": "amazon.titan-embed-text-v1"},  # another model
    {"embedding_dimension": 512},                      # same model, another dimension
    {"api_model_name": ""},                            # no upstream name: never assumed equal
])
def test_any_other_embedding_change_still_requires_an_empty_substrate(other):
    db = SessionLocal()
    try:
        _workspace(db, DEFAULT_WORKSPACE_ID, GUARD_SUBSTRATE)
        busy = FakeOS({"launchpad-t1-*": [{"index": "launchpad-t1-memory", "docs.count": "9"}]})
        with pytest.raises(AppError) as exc:
            embedding_guard.guard(db, _row(**other), factory=_factory(busy))
        assert exc.value.code == "embedding.reindex_required"
    finally:
        db.close()


def test_vectors_compatible_needs_both_rows():
    assert embedding_guard.vectors_compatible(None, _row()) is False
    assert embedding_guard.vectors_compatible(_row(), None) is False


# ── deploy: the active OpenAI-compatible embedding row rides in the Runtime environment ──

PLAIN = AgentSpec(name="litellm-only-agent", method="zip_runtime", system_prompt="x",
                  memory=MemoryConfig(short_term=True, long_term=True))
RESOURCES = {"memory_id": "launchpad_memory-default", "memory_bucket": "mem",
             "memory_queue_url": "https://sqs/q", "memory_os_endpoint": "https://os.example",
             "memory_prefix": "memory"}


def test_the_active_embedding_row_is_baked_into_the_runtime_environment(monkeypatch):
    monkeypatch.setattr(embedding_backend, "message_block", lambda: dict(DESCRIPTOR))
    env = runtime_environment(PLAIN, RESOURCES)
    assert json.loads(env["LAUNCHPAD_MEMORY_EMBEDDING"]) == DESCRIPTOR
    assert " " not in env["LAUNCHPAD_MEMORY_EMBEDDING"]  # compact: one env value
    # a KB-only agent (no memory) searches with the same embedder
    kb_only = PLAIN.model_copy(update={
        "memory": MemoryConfig(short_term=False, long_term=False),
        "knowledge_bases": [KnowledgeBaseRef(kb_id="kb1", name="kb")]})
    assert "LAUNCHPAD_MEMORY_EMBEDDING" in runtime_environment(kb_only, RESOURCES)
    # neither memory substrate nor a KB: nothing embeds, nothing is written
    bare = PLAIN.model_copy(update={"memory": MemoryConfig(short_term=False, long_term=False)})
    assert "LAUNCHPAD_MEMORY_EMBEDDING" not in runtime_environment(bare, RESOURCES)
    assert "LAUNCHPAD_MEMORY_EMBEDDING" not in runtime_environment(PLAIN, {})


def test_the_suite_gateway_row_is_what_a_deploy_bakes_in():
    """No stub: the registry's active embedding row (the suite's gateway) is the descriptor."""
    baked = json.loads(runtime_environment(PLAIN, RESOURCES)["LAUNCHPAD_MEMORY_EMBEDDING"])
    assert baked["model_id"] == "modelgw.amazon.titan-embed-text-v2:0"
    assert (baked["kind"], baked["api_model_name"], baked["dimension"]) == (
        "openai_compatible", TITAN, 1024)
    assert baked["credential_provider"] == "launchpad-modelgw-t1"
    assert "model_region" not in baked


@pytest.mark.empty_registry
def test_without_an_embedding_model_nothing_is_baked_in():
    """A fresh environment: no embedding row, so the deployer writes no descriptor."""
    assert "LAUNCHPAD_MEMORY_EMBEDDING" not in runtime_environment(PLAIN, RESOURCES)


# ── the rendered memory library ──────────────────────────────────────────────────────────


@pytest.fixture
def mod(tmp_path, monkeypatch):
    for key, value in MEM_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LAUNCHPAD_MEMORY_EMBEDDING", json.dumps(DESCRIPTOR))
    return _load(SPEC, tmp_path, monkeypatch, "litellm_only_main")


def test_the_library_embeds_through_the_openai_compatible_provider(mod, monkeypatch):
    """No AWS model client: the provider's key comes from Identity like any provider's, and
    the request is ``POST {base_url}/embeddings``."""
    identity, _ = _wire_identity(mod, monkeypatch)
    mod._PROVIDER_API_KEYS.clear()
    monkeypatch.setattr(mod.boto3, "client", lambda *a, **kw: pytest.fail("no boto3 client"))
    mod._MEMORY_CLIENTS.pop("emb", None)
    emb = mod._fakes["real"]["_memory_embedder"]()
    assert isinstance(emb, mod.OpenAICompatibleEmbedder) and emb.api_model_name == TITAN
    assert identity.calls == [{"workloadIdentityToken": "wl-token",
                               "resourceCredentialProviderName": "launchpad-litellm"}]
    posted: list = []

    def post(url, headers, body):
        posted.append((url, headers, json.loads(body)))
        return json.dumps({"data": [{"embedding": [0.5] * 1024}]}).encode()

    emb._post = post
    assert emb.embed("x" * 9000) == [0.5] * 1024
    ((url, headers, body),) = posted
    assert url == f"{LITELLM_BASE}/embeddings"
    assert headers["Authorization"].startswith("Bearer ") and body["model"] == TITAN
    assert len(body["input"]) == 8000  # the descriptor's max_chars
    assert mod._fakes["real"]["_memory_embedder"]() is emb  # cached per process


def test_a_wrong_dimension_is_refused_and_an_auth_refusal_re_resolves_the_key_once(mod):
    emb = mod.OpenAICompatibleEmbedder(
        base_url=LITELLM_BASE, api_key="old", api_model_name=TITAN, dimension=1024,
        post=lambda url, headers, body: json.dumps(
            {"data": [{"embedding": [0.1] * 3}]}).encode())
    with pytest.raises(RuntimeError, match="3-dimensional"):
        emb.embed("x")
    seen: list[str] = []

    def post(url, headers, body):
        seen.append(headers["Authorization"])
        if len(seen) == 1:
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, io.BytesIO(b""))
        return json.dumps({"data": [{"embedding": [0.1, 0.2]}]}).encode()

    emb = mod.OpenAICompatibleEmbedder(
        base_url=LITELLM_BASE, api_key="old", api_model_name=TITAN, post=post,
        refresh_key=lambda: "new")
    assert emb.embed("x") == [0.1, 0.2]
    assert seen == ["Bearer old", "Bearer new"]


def test_the_hook_stamps_its_extraction_message_with_the_embedding_row(mod):
    assert mod._memory_env()["embedding"] == DESCRIPTOR
    source = (mod.__file__ and open(mod.__file__, encoding="utf-8").read())
    assert 'message["embedding"] = env["embedding"]' in source


@pytest.mark.parametrize("value", ["", "not json", json.dumps({**DESCRIPTOR, "kind": "other"}),
                                   json.dumps({**DESCRIPTOR, "base_url": None})])
def test_an_absent_or_unusable_descriptor_embeds_nothing_and_says_why(mod, monkeypatch, value):
    """An agent deployed while no embedding model was registered (or carrying a descriptor
    this library cannot use) has no embedder: the call raises with what to do, and nothing
    falls back to a built-in model."""
    monkeypatch.setenv("LAUNCHPAD_MEMORY_EMBEDDING", value)
    monkeypatch.setattr(mod.boto3, "client", lambda *a, **kw: pytest.fail("no boto3 client"))
    assert mod._memory_embedding_descriptor() is None
    assert mod._memory_env()["embedding"] is None
    mod._MEMORY_CLIENTS.pop("emb", None)
    with pytest.raises(RuntimeError, match="no embedding model"):
        mod._fakes["real"]["_memory_embedder"]()


def test_refresh_api_key_drops_the_cache_and_exchanges_again(mod, monkeypatch):
    identity, _ = _wire_identity(mod, monkeypatch)
    mod._PROVIDER_API_KEYS.clear()
    mod._resolve_api_key("launchpad-litellm")
    mod._resolve_api_key("launchpad-litellm")
    assert len(identity.calls) == 1
    mod._memory_refresh_api_key("launchpad-litellm")
    assert len(identity.calls) == 2
