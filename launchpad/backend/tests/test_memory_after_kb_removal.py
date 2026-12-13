"""Long-term memory after the knowledge-base module left (1.0.10): written as before, read as
before. The knowledge-base code shared the OpenSearch core, the extractor Lambda and its queue
with memory, so this walks the one path that must not have moved, end to end, through the
real rendered runtime library and the real extractor handler (fakes for S3, SQS, OpenSearch,
the models):

1. a turn the runtime library records becomes long-term records the next turn recalls;
2. a knowledge-base message still on the queue when the new extractor takes over is dropped
   and does not hold up the memory message next to it.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
import types
from datetime import UTC, datetime
from pathlib import Path

import pytest
from strands.hooks import AfterInvocationEvent

from app.services import opensearch_http as core
from tests.memory_fakes import FakeChat, sent_by_agent
from tests.test_memory_runtime import MEM_ENV, SPEC
from tests.test_memory_runtime import _load as load_runtime

LAMBDA_DIR = Path(__file__).resolve().parents[1] / "lambdas" / "memory_extractor"
ACTOR, SESSION = "agent1__river", "sess-1"
T0 = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    for key, value in MEM_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LAUNCHPAD_ENV_NAME", "t1")
    return load_runtime(SPEC, tmp_path, monkeypatch, "mem_after_kb")


@pytest.fixture
def handler(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_ENV_NAME", "t1")
    monkeypatch.syspath_prepend(str(LAMBDA_DIR))
    sys.modules.pop("opensearch_http", None)
    spec = importlib.util.spec_from_file_location("mem_after_kb_handler", LAMBDA_DIR / "handler.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop("opensearch_http", None)


def _record_a_turn(runtime, prompt: str, answer: str) -> dict:
    """What the runtime library does after a turn: one event in S3, one queue message."""
    (hook,) = runtime.make_memory_hooks(ACTOR, SESSION)
    callbacks = {}
    hook.register_hooks(types.SimpleNamespace(
        add_callback=lambda kind, cb: callbacks.__setitem__(kind, cb)))
    agent = types.SimpleNamespace(messages=[
        {"role": "user", "content": [{"text": prompt}]},
        {"role": "assistant", "content": [{"text": answer}]},
    ])
    callbacks[AfterInvocationEvent](types.SimpleNamespace(agent=agent, result=answer))
    return runtime._fakes["sqs"].sent[-1][1]


def _deps(handler, runtime, outputs):
    """The extractor on the runtime's own stand-ins: the event the runtime wrote is the one
    it reads, the index it writes is the one the runtime recalls from."""
    os_ = runtime._fakes["os"]
    os_.ensure_index(core.jobs_index("t1"), core.jobs_index_body())
    return handler.Deps(
        s3=runtime._fakes["s3"], opensearch=os_, chat=FakeChat(outputs),
        embedder=runtime._fakes["emb"], now=lambda: T0,
        env={"extract_model": "modelgw.glm-5.3", "context_events": 4},
    )


def test_a_recorded_turn_is_written_to_long_term_memory_and_recalled(runtime, handler):
    message = _record_a_turn(runtime, "I like green tea and live in Ningxia.", "Noted!")
    assert message["kind"] == "memory_extract" and message["long_term"] is True
    deps = _deps(handler, runtime, [
        '["User likes green tea", "User lives in Ningxia"]',
        '[{"preference": "concise answers", "category": "style"}]',
        "Chatted about tea.",
    ])
    out = handler.process_message(message, deps)
    assert out["status"] == "COMPLETED"
    assert (out["counts"]["facts"], out["counts"]["preferences"]) == (2, 1)
    # written: under this store, this actor, in the environment's memory index only
    records = runtime._fakes["os"].indices[core.memory_index("t1")]
    assert {r["store_id"] for r in records.values()} == {MEM_ENV["LAUNCHPAD_MEMORY_ID"]}
    assert {r["actor_id"] for r in records.values()} == {ACTOR}
    assert set(runtime._fakes["os"].indices) == {core.memory_index("t1"), core.jobs_index("t1")}
    # read: the next turn's recall finds them
    recalled = runtime.recall_context(ACTOR, "what tea do I like?")
    assert "User likes green tea" in recalled and "concise answers" in recalled
    hits = runtime.make_memory_store(ACTOR).search("green tea", top_k=3)
    assert "User likes green tea" in {h["text"] for h in hits}


@pytest.mark.parametrize("kind", ["kb_ingest", "kb_ingest_doc"])
def test_a_knowledge_base_message_left_on_the_queue_is_dropped_beside_a_memory_one(
    runtime, handler, monkeypatch, caplog, kind,
):
    message = _record_a_turn(runtime, "I like green tea.", "Noted!")
    deps = _deps(handler, runtime, ['["User likes green tea"]', "[]", "Tea."])
    monkeypatch.setattr(handler, "default_deps", lambda: deps)
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    left = {"kind": kind, "kb_id": "KBAAA", "ds_id": "DS1", "job_id": "j1",
            "uri": "s3://bkt/kb/KBAAA/docs/a.md"}
    blocks = [message[name] for name in ("extract_model", "embedding") if name in message]
    event = sent_by_agent(
        monkeypatch, deps.s3, MEM_ENV["LAUNCHPAD_MEMORY_BUCKET"], ACTOR.split("__")[0],
        {"Records": [{"messageId": "m-kb", "body": json.dumps(left)},
                     {"messageId": "m-mem", "body": json.dumps(message)}]},
        providers=tuple((b["credential_provider"], b["base_url"]) for b in blocks))
    # neither is redelivered: the knowledge-base one cannot be done any more
    assert handler.lambda_handler(event, None) == {"batchItemFailures": []}
    outcomes = {r.getMessage().split()[0]: r.getMessage() for r in caplog.records
                if r.name == "launchpad.memory_extractor"}
    assert "outcome=poison" in outcomes["message=m-kb"]
    assert "outcome=ok" in outcomes["message=m-mem"]
    assert "User likes green tea" in runtime.recall_context(ACTOR, "tea?")
    # nothing of the module was written anywhere
    assert set(runtime._fakes["os"].indices) == {core.memory_index("t1"), core.jobs_index("t1")}
    assert not [key for (_, key) in runtime._fakes["s3"].objects if key.startswith("kb/")]
