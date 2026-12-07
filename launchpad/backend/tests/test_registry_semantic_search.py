"""The catalogue's search finds a record by what it means, not only by its letters
(a skill described as
「把一句通知改写成‘青禾体’公文…」 is found by 「改写公文」, which a literal FTS5 / LIKE
search misses).

Through the real route, on the real local backend; the embedding endpoint is the one
stand-in (`StandInEmbedder`: a bag of characters, so two texts sharing characters are
near each other whatever their order).
"""

from __future__ import annotations

import math

import pytest

from app.models.ledger import Agent
from app.services import registry_backend, registry_search
from tests import test_visibility as tv
from tests.conftest import ws_ctx
from tests.test_mutation_ownership import _record

app, admin, ada, bob = tv.app, tv.admin, tv.ada, tv.bob

URL = "/api/registry/records/search"
SKILL = "notice-rewriter"
SKILL_DESCRIPTION = "把一句通知改写成‘青禾体’公文，保留时间、地点和负责人"


class StandInEmbedder:
    """`embed(text) -> list[float]`: one dimension per character seen, L2-normalised."""

    DIM = 4096

    def __init__(self) -> None:
        self.calls: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        vector = [0.0] * self.DIM
        for ch in text:
            if ch.strip():
                vector[ord(ch) % self.DIM] += 1.0
        norm = math.sqrt(sum(x * x for x in vector)) or 1.0
        return [x / norm for x in vector]


def _skill(name: str, description: str) -> dict:
    return registry_backend.build_skills_descriptors(
        skill_md=f"---\nname: {name}\n---\n{description}",
        definition={"name": name, "description": description, "path": f"s3://b/skills/{name}/"},
    )


@pytest.fixture
def seeded(client):
    backend = registry_backend.get_backend()
    ws = ws_ctx()
    backend.upsert_record(ws, name=SKILL, description=SKILL_DESCRIPTION,
                          descriptor_type="AGENT_SKILLS",
                          descriptors=_skill(SKILL, SKILL_DESCRIPTION))
    backend.upsert_record(ws, name="expense-report-writer", description="Draft expense reports",
                          descriptor_type="AGENT_SKILLS",
                          descriptors=_skill("expense-report-writer", "Draft expense reports"))
    backend.upsert_record(
        ws, name="hr-database", description="employee lookup", descriptor_type="MCP",
        descriptors=registry_backend.build_mcp_descriptors(
            target="hr-database", description="employee lookup",
            gateway_url="https://gw.internal/mcp", tools=None))
    registry_search.reset_cache()
    yield client
    registry_search.reset_cache()


@pytest.fixture
def embedder(monkeypatch):
    stand_in = StandInEmbedder()
    monkeypatch.setattr(registry_search, "_embedder", lambda: stand_in)
    return stand_in


def _search(client, q: str) -> dict:
    res = client.get(URL, params={"q": q})
    assert res.status_code == 200, res.text
    return res.json()


def test_a_paraphrase_finds_the_record_its_words_do_not(seeded, embedder):
    """No record contains 「改写公文」 as written."""
    body = _search(seeded, "改写公文")
    assert body["mode"] == "semantic"
    assert body["records"], "a paraphrase of the description found nothing"
    top = body["records"][0]
    assert top["name"] == SKILL
    assert top["match"] == "semantic"
    assert 0 < top["score"] <= 1
    # nearest first
    scores = [r["score"] for r in body["records"] if r["match"] == "semantic"]
    assert scores == sorted(scores, reverse=True)
    assert body["semantic_count"] == len(scores) and body["keyword_count"] == 0


def test_a_literal_hit_still_comes_first_and_is_marked(seeded, embedder):
    body = _search(seeded, "青禾体")
    first = body["records"][0]
    assert (first["name"], first["match"]) == (SKILL, "keyword")
    assert body["keyword_count"] == 1
    # the literal hit is listed once, not again among the near ones
    assert [r["name"] for r in body["records"]].count(SKILL) == 1


@pytest.mark.empty_registry
def test_without_an_embedding_model_it_says_keyword_search(seeded):
    """Nothing registered: the answer is the literal search, and it says so — the page
    then calls the button 关键词搜索 and names what is missing."""
    body = _search(seeded, "改写公文")
    assert body["mode"] == "keyword"
    assert body["reason"] == "no_embedding_model"
    assert body["records"] == []
    hit = _search(seeded, "青禾体")
    assert [r["name"] for r in hit["records"]] == [SKILL]
    assert hit["records"][0]["match"] == "keyword"


def test_an_embedding_endpoint_that_fails_leaves_the_literal_search(seeded, monkeypatch):
    class Broken:
        def embed(self, text: str) -> list[float]:
            raise RuntimeError("embeddings endpoint answered 503: upstream text")

    monkeypatch.setattr(registry_search, "_embedder", lambda: Broken())
    body = _search(seeded, "青禾体")
    assert body["mode"] == "keyword" and body["reason"] == "embedding_unavailable"
    assert [r["name"] for r in body["records"]] == [SKILL]
    assert "upstream text" not in str(body)


def test_record_vectors_are_embedded_once(seeded, embedder):
    _search(seeded, "改写公文")
    first = len(embedder.calls)
    assert first == 4  # the query + three records
    _search(seeded, "报销")
    assert len(embedder.calls) == first + 1  # only the new query


def test_an_edited_record_is_embedded_again(seeded, embedder):
    _search(seeded, "改写公文")
    backend = registry_backend.get_backend()
    record = next(r for r in backend.list_records(ws_ctx()) if r["name"] == "hr-database")
    backend.update_record(ws_ctx(), record["recordId"], description="把会议纪要改写成公文")
    body = _search(seeded, "改写公文")
    names = [r["name"] for r in body["records"]]
    assert names.index("hr-database") < names.index("expense-report-writer")


def test_a_hidden_record_is_not_found_by_meaning(admin, ada, bob, embedder):
    """Workspace isolation: the same visibility as the list — a member does not find, by
    meaning, the A2A record of an agent hidden from them."""
    registry_search.reset_cache()
    ada_id, _ada_client = ada
    _bob_id, bob_client = bob
    hidden = _record(ada_id, name="ada-agent", record_type="A2A")
    tv._add(Agent(
        name="ada-agent", method="zip_runtime", status="active", created_by=ada_id,
        created_by_name="ada", registry_record_id=hidden,
        spec={"name": "ada-agent", "method": "zip_runtime", "system_prompt": "p"},
    ))
    _record(None, name="shared-tool")
    assert "ada-agent" in [r["name"] for r in _search(bob_client, "agent of ada")["records"]]
    tv._isolate()
    assert "ada-agent" not in [r["name"] for r in _search(bob_client, "agent of ada")["records"]]
    assert "ada-agent" in [r["name"] for r in _search(admin, "agent of ada")["records"]]


def test_only_the_nearest_are_listed(seeded, embedder):
    backend = registry_backend.get_backend()
    for i in range(registry_search.SEMANTIC_TOP_K + 5):
        backend.upsert_record(
            ws_ctx(), name=f"filler-{i:02d}", description=f"公文 模板 {i}",
            descriptor_type="AGENT_SKILLS", descriptors=_skill(f"filler-{i:02d}", f"公文 模板 {i}"))
    body = _search(seeded, "改写通知")
    semantic = [r for r in body["records"] if r["match"] == "semantic"]
    assert len(semantic) == registry_search.SEMANTIC_TOP_K
