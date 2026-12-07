"""Catalogue search (`GET /api/registry/records/search`): the records that contain the
words, then the records nearest in meaning.

The local registry's own search is literal (`registry_local.search_records`: FTS5 prefix
match, `LIKE` beside it) — a query that paraphrases a description finds nothing, and a run
of Chinese characters is one token. This module adds the second half on the embedding model
the platform already has (`embedding_backend`, the row memory and knowledge bases use): the
query and every record's text are embedded and the records are ordered by cosine similarity.

* The literal hits come first, marked ``match: "keyword"``; then at most `SEMANTIC_TOP_K`
  other records, nearest first, marked ``match: "semantic"`` with their ``score``. There is
  no similarity threshold: what counts as near differs from one embedding model to the
  next, so the answer is an ordering with its figures, not a cut.
* Record vectors are kept in this process, keyed by the embedding row and a digest of the
  text, so a record is embedded once and again only after its text changed. Nothing is
  written to the ledger; a restart embeds them again on the first search.
* Without an active embedding row, or when the endpoint fails, the answer is the literal
  search alone and says so (``mode: "keyword"``, ``reason``) — the console then names the
  button for what it does. The endpoint's text goes to the log, never into the answer.

Callers pass the records they may show (`visible`): visibility is the router's.
"""

from __future__ import annotations

import hashlib
import logging
import math
import threading
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from app.services import embedding_backend
from app.services.registry_local import build_search_text
from app.services.workspace import WorkspaceContext

logger = logging.getLogger("launchpad.registry.search")

MODE_SEMANTIC = "semantic"
MODE_KEYWORD = "keyword"
REASON_NO_MODEL = "no_embedding_model"
REASON_UNAVAILABLE = "embedding_unavailable"

KEYWORD_MAX = 20
SEMANTIC_TOP_K = 10
# descriptor text beyond this adds little to what a record is about
_RECORD_TEXT_MAX = 4000
_EMBED_WORKERS = 4
_CACHE_MAX = 4096

_cache: OrderedDict[tuple[str, str], list[float]] = OrderedDict()
_cache_lock = threading.Lock()


def reset_cache() -> None:
    with _cache_lock:
        _cache.clear()


def record_text(record: dict[str, Any]) -> str:
    """What a record is about: its name, its description and the words of its descriptor
    (the same flattening the literal index uses)."""
    parts = [
        str(record.get("name") or ""),
        str(record.get("description") or ""),
        build_search_text(str(record.get("descriptorType") or ""), record.get("descriptors")),
    ]
    return "\n".join(p for p in parts if p.strip())[:_RECORD_TEXT_MAX]


def _row_key(row: Any) -> str:
    return "|".join(str(getattr(row, name, "") or "") for name in (
        "model_id", "provider", "base_url", "api_model_name", "embedding_dimension"))


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def _record_vectors(embedder: Any, row_key: str, texts: dict[str, str]) -> dict[str, list[float]]:
    """``{record id: vector}``; a text seen before is not sent again."""
    out: dict[str, list[float]] = {}
    missing: dict[str, tuple[str, str]] = {}
    with _cache_lock:
        for record_id, text in texts.items():
            key = (row_key, hashlib.sha256(text.encode("utf-8")).hexdigest())
            hit = _cache.get(key)
            if hit is not None:
                _cache.move_to_end(key)
                out[record_id] = hit
            else:
                missing[record_id] = (key[1], text)
    if missing:
        ids = list(missing)
        with ThreadPoolExecutor(max_workers=min(_EMBED_WORKERS, len(ids))) as pool:
            vectors = list(pool.map(lambda rid: embedder.embed(missing[rid][1]), ids))
        with _cache_lock:
            for record_id, vector in zip(ids, vectors, strict=True):
                _cache[(row_key, missing[record_id][0])] = vector
                out[record_id] = vector
            while len(_cache) > _CACHE_MAX:
                _cache.popitem(last=False)
    return out


def _embedder() -> Any:
    """The hub's embedder on the active row — the seam the hermetic suite closes."""
    return embedding_backend.build_embedder()


def search(
    workspace: WorkspaceContext,
    backend: Any,
    query: str,
    visible: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
) -> dict[str, Any]:
    """``{records, mode, reason, keyword_count, semantic_count}`` — every record carries
    ``match`` and ``score`` (``None`` on a literal hit)."""
    keyword = visible(backend.search_records(workspace, query, KEYWORD_MAX))
    records = [{**r, "match": MODE_KEYWORD, "score": None} for r in keyword]

    def answer(mode: str, reason: str | None, semantic: int = 0) -> dict[str, Any]:
        return {"records": records, "mode": mode, "reason": reason,
                "keyword_count": len(keyword), "semantic_count": semantic}

    if not query.strip():
        return answer(MODE_KEYWORD, None)
    row = embedding_backend.active_row()
    if row is None:
        return answer(MODE_KEYWORD, REASON_NO_MODEL)
    found = {str(r.get("recordId")) for r in keyword}
    others = [r for r in visible(backend.list_records(workspace))
              if str(r.get("recordId")) not in found]
    texts = {str(r["recordId"]): record_text(r) for r in others}
    texts = {rid: text for rid, text in texts.items() if text}
    try:
        embedder = _embedder()
        query_vector = embedder.embed(query)
        vectors = _record_vectors(embedder, _row_key(row), texts)
    except Exception as exc:  # noqa: BLE001 — the literal answer stands; the reason is logged
        logger.warning("registry search: embedding failed (%s: %s) — literal matches only",
                       type(exc).__name__, exc)
        return answer(MODE_KEYWORD, REASON_UNAVAILABLE)
    scored = sorted(
        ((_cosine(query_vector, vectors[str(r["recordId"])]), r)
         for r in others if str(r["recordId"]) in vectors),
        key=lambda pair: pair[0], reverse=True,
    )[:SEMANTIC_TOP_K]
    records.extend({**r, "match": MODE_SEMANTIC, "score": round(score, 4)} for score, r in scored)
    return answer(MODE_SEMANTIC, None, len(scored))
