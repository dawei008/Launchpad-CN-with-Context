"""memory-extractor Lambda: driven in-process with fakes — no AWS, no network."""

import dataclasses
import importlib.util
import json
import logging
import sys
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from app.services import opensearch_http as core
from tests.memory_fakes import FakeChat, FakeEmbedder, FakeOpenSearch, FakeS3, sent_by_agent

LAMBDA_DIR = Path(__file__).resolve().parents[1] / "lambdas" / "memory_extractor"
T0 = datetime(2026, 10, 9, 12, 0, tzinfo=UTC)
BUCKET = "bkt"
STORE = "launchpad_memory-default"
ACTOR = "agent1__river"


@pytest.fixture(scope="module")
def handler():
    # `import opensearch_http` inside handler.py resolves the same way it does in Lambda.
    sys.path.insert(0, str(LAMBDA_DIR))
    spec = importlib.util.spec_from_file_location(
        "memory_extractor_handler", LAMBDA_DIR / "handler.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    sys.path.remove(str(LAMBDA_DIR))


def _deps(handler, outputs):
    emb, os_ = FakeEmbedder(), FakeOpenSearch()
    for name, body in (
        (core.memory_index("t1"), core.memory_index_body()),
        (core.jobs_index("t1"), core.jobs_index_body()),
    ):
        os_.ensure_index(name, body)
    return handler.Deps(
        s3=FakeS3(),
        opensearch=os_,
        chat=FakeChat(outputs),
        embedder=emb,
        now=lambda: T0,
        env={"extract_model": "modelgw.glm-5.3", "context_events": 4},
    )


def _sent(monkeypatch, deps, event, providers=()):
    """The event as the agent's own (registered) role sent it — what the function's entry
    point acts on (`tests/test_memory_extractor_sender.py` has every other sender)."""
    return sent_by_agent(monkeypatch, deps.s3, BUCKET, ACTOR.split("__")[0], event, providers)


def _event(deps, prompt, answer, session="sess-1", ts=T0):
    ev = core.turn_event(ACTOR, session, prompt, answer, ts)
    event_name = core.event_key(ts, ev["eventId"][:8])
    key = f"memory/{STORE}/{ACTOR}/session_{session}/events/{event_name}"
    deps.s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(ev).encode())
    return key, ev


# The default `actor_summary_interval` is 1 (memory recall freshness): a test that
# scripts exactly three model outputs (facts, preferences, summary) pins the roll out with this.
NO_ROLL = {"actor_summary_interval": 5}


def _msg(key, long_term=True, merge=None):
    body = {
        "kind": "memory_extract",
        "store_id": STORE,
        "workspace_id": "default",
        "actor_id": ACTOR,
        "session_id": "sess-1",
        "event_key": key,
        "long_term": long_term,
        "bucket": BUCKET,
    }
    if merge is not None:
        body["merge"] = merge
    return body


def test_memory_extract_writes_facts_preferences_and_a_summary(handler):
    deps = _deps(
        handler,
        [
            '["User likes green tea", "User lives in Ningxia"]',
            '[{"preference": "concise answers", "category": "style"}]',
            "Chatted about tea.",
        ],
    )
    key, ev = _event(deps, "I like green tea and live in Ningxia. Keep answers short.", "Noted!")
    out = handler.process_message(_msg(key), deps)
    assert out["status"] == "COMPLETED"
    # the v2 counters are additive; a first extraction adds everything and merges nothing
    assert out["counts"] == {
        "facts": 2, "preferences": 1, "summaries": 1, "duplicates": 0,
        "updates": 0, "supersedes": 0, "deletes": 0, "noops": 0,
        "consolidated": 0, "expired": 0, "actor_summary": 0,
    }
    by_ns = {}
    for d in deps.opensearch.indices[core.memory_index("t1")].values():
        by_ns.setdefault(d["namespace"], []).append(d)
    assert sorted(x["text"] for x in by_ns[f"/facts/{ACTOR}"]) == [
        "User likes green tea",
        "User lives in Ningxia",
    ]
    pref = by_ns[f"/preferences/{ACTOR}"][0]
    assert json.loads(pref["text"]) == {"preference": "concise answers", "category": "style"}
    assert pref["strategy"] == "user_preference"
    summ = by_ns[f"/summaries/{ACTOR}/sess-1"][0]
    assert json.loads(summ["text"]) == {"summary": "Chatted about tea."}
    assert summ["session_id"] == "sess-1"
    for d in deps.opensearch.indices[core.memory_index("t1")].values():
        assert d["store_id"] == STORE
        assert d["workspace_id"] == "default"
        assert d["actor_id"] == ACTOR
        assert len(d["embedding"]) == 16
        assert d["source_event_ids"] == [ev["eventId"]]
        assert d["created_at"] == T0.isoformat()
        # every new record is written ACTIVE with the v2 fields
        assert d["updated_at"] == T0.isoformat() and d["last_op"] == "add"
        assert 0.0 < d["confidence"] <= 1.0 and core.record_is_active(d)
    job = deps.opensearch.get_doc(core.jobs_index("t1"), out["job_id"])
    assert job["status"] == "COMPLETED"
    assert job["kind"] == "memory_extract"
    assert job["strategy_ids"] == ["semantic", "user_preference", "summarization"]
    assert job["actor_id"] == ACTOR
    assert job["session_id"] == "sess-1"
    assert job["updated_at"] == T0.isoformat()
    # GLM, maxTokens >= 256; the reasoningContent block was ignored.
    for call in deps.chat.converse_calls:
        assert call["modelId"] == "modelgw.glm-5.3"


def test_unanswered_turn_is_skipped_without_a_model_call(handler):
    """an event whose ASSISTANT part is empty (a failed turn) is SKIPPED — no model
    call, no fact, preference or summary record."""
    deps = _deps(handler, ["[]", "[]", "The lodging cap is 1100 yuan for ministers."])
    key, _ = _event(deps, "去上海出差住宿标准是多少？", "")
    out = handler.process_message(_msg(key), deps)
    assert out["status"] == "SKIPPED"
    assert deps.chat.converse_calls == []
    assert not deps.opensearch.indices[core.memory_index("t1")]
    job = deps.opensearch.get_doc(core.jobs_index("t1"), out["job_id"])
    assert job["status"] == "SKIPPED" and "no assistant answer" in job["skip_reason"]
    # whitespace-only is no answer either
    key2, _ = _event(deps, "你好", " \n ", ts=T0.replace(minute=1))
    assert handler.process_message(_msg(key2), deps)["status"] == "SKIPPED"
    assert deps.chat.converse_calls == []


def test_unanswered_context_turns_never_reach_the_prompt(handler):
    """an earlier unanswered turn in the context window is dropped from the
    transcript, so the summarizer is never handed a bare question to answer."""
    deps = _deps(handler, ["[]", "[]", "Chatted about tea."])
    _event(deps, "去上海出差住宿标准是多少？", "", ts=T0)
    key, _ = _event(deps, "I like tea", "Noted.", ts=T0.replace(minute=1))
    out = handler.process_message(_msg(key, merge=NO_ROLL), deps)
    assert out["status"] == "COMPLETED"
    prompts = [c["messages"][0]["content"][0]["text"] for c in deps.chat.converse_calls]
    assert prompts and all("住宿标准" not in p for p in prompts)
    assert all("USER: I like tea" in p for p in prompts)


def test_extraction_prompts_forbid_answering_or_outside_knowledge(handler):
    """every extraction/summary prompt records only what was said."""
    for prompt in (handler.SUMMARY_PROMPT, handler.ACTOR_SUMMARY_PROMPT,
                   handler.FACTS_PROMPT, handler.PREFERENCES_PROMPT):
        assert "Never answer the user's questions" in prompt
        assert "outside knowledge" in prompt


def test_duplicates_are_skipped_at_cosine_0_92(handler):
    deps = _deps(handler, ['["User likes green tea"]', "[]", "s"])
    key, _ = _event(deps, "tea", "ok")
    handler.process_message(_msg(key), deps)
    deps.chat.outputs = ['["User likes green tea"]', "[]", "s2"]
    key2, _ = _event(deps, "tea again", "ok", ts=T0.replace(minute=1))
    out = handler.process_message(_msg(key2), deps)
    assert out["counts"]["facts"] == 0
    assert out["counts"]["duplicates"] == 1
    docs = list(deps.opensearch.indices[core.memory_index("t1")].values())
    assert len([d for d in docs if d["strategy"] == "semantic"]) == 1
    # summary upserted, not duplicated
    assert len([d for d in docs if d["strategy"] == "summarization"]) == 1


def test_redelivery_of_a_completed_event_is_a_noop(handler):
    deps = _deps(handler, ['["A"]', "[]", "s"])
    key, _ = _event(deps, "a", "b")
    first = handler.process_message(_msg(key, merge=NO_ROLL), deps)
    again = handler.process_message(_msg(key, merge=NO_ROLL), deps)
    assert again == {
        "job_id": first["job_id"],
        "status": "COMPLETED",
        "skipped": "already completed",
    }
    assert len(deps.chat.converse_calls) == 3


def test_short_term_only_messages_record_a_skipped_job(handler):
    deps = _deps(handler, [])
    key, _ = _event(deps, "a", "b")
    out = handler.process_message(_msg(key, long_term=False), deps)
    assert out["status"] == "SKIPPED"
    assert deps.chat.converse_calls == []


def test_model_garbage_fails_soft_per_strategy(handler):
    deps = _deps(handler, ["not json at all", '[{"preference": "x"}]', "sum"])
    key, _ = _event(deps, "a", "b")
    out = handler.process_message(_msg(key), deps)
    assert out["status"] == "COMPLETED"
    assert out["counts"]["facts"] == 0
    assert out["counts"]["preferences"] == 1
    job = deps.opensearch.get_doc(core.jobs_index("t1"), out["job_id"])
    assert "semantic" in job["warnings"][0]


def test_a_missing_event_file_fails_the_job_and_is_dropped_not_retried(handler):
    """the agent's memory snapshots are deleted with the agent
    (teardown); a turn enqueued just before has nothing left to read. Redelivering it
    could never succeed — record the failure, acknowledge, drop."""
    deps = _deps(handler, [])
    with pytest.raises(handler.DroppedMessage):
        handler.process_message(
            _msg(f"memory/{STORE}/{ACTOR}/session_sess-1/events/nope.json"), deps
        )
    (job,) = deps.opensearch.indices[core.jobs_index("t1")].values()
    assert job["status"] == "FAILED"
    assert "nope.json" in job["failure_reason"] and "dropped" in job["failure_reason"]


class _FlakyS3(FakeS3):
    """A transient S3 error (SlowDown) for one key — the retryable case."""

    def get_object(self, *, Bucket, Key, **kw):
        if Key.endswith("slow.json"):
            raise ClientError({"Error": {"Code": "SlowDown", "Message": "busy"}}, "GetObject")
        return super().get_object(Bucket=Bucket, Key=Key, **kw)


def test_lambda_handler_reports_partial_batch_failures(handler, monkeypatch, caplog):
    deps = _deps(handler, ['["A"]', "[]", "s"])
    flaky = _FlakyS3()
    flaky.objects = deps.s3.objects
    deps.s3 = flaky
    key, _ = _event(deps, "a", "b")
    monkeypatch.setattr(handler, "default_deps", lambda: deps)
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    events = key.rsplit("/", 1)[0]
    event = {
        "Records": [
            {"messageId": "m1", "body": json.dumps(_msg(key))},
            {"messageId": "m2", "body": json.dumps(_msg(f"{events}/slow.json"))},
            {"messageId": "m3", "body": "not json"},
            {"messageId": "m4", "body": json.dumps(_msg(f"{events}/gone.json"))},
        ]
    }
    event = _sent(monkeypatch, deps, event)
    # m2 is transient -> retried; m3 is poison and m4's agent is gone -> both dropped.
    assert handler.lambda_handler(event, None) == {"batchItemFailures": [{"itemIdentifier": "m2"}]}
    # exactly one line per message, naming id / kind / job / outcome / duration
    lines = {r.getMessage().split()[0]: r for r in caplog.records
             if r.name == "launchpad.memory_extractor"}
    assert set(lines) == {"message=m1", "message=m2", "message=m3", "message=m4"}
    outcomes = {k: dict(p.split("=", 1) for p in r.getMessage().split(" detail=")[0].split())
                for k, r in lines.items()}
    assert outcomes["message=m1"]["outcome"] == "ok"
    assert outcomes["message=m1"]["kind"] == "memory_extract"
    assert outcomes["message=m1"]["job"] == handler.message_job_id(_msg(key))
    assert outcomes["message=m2"]["outcome"] == "retry"
    assert outcomes["message=m3"]["outcome"] == "poison"
    assert outcomes["message=m4"]["outcome"] == "dropped"
    assert all("duration_ms" in o for o in outcomes.values())
    assert lines["message=m1"].levelno == logging.INFO
    assert lines["message=m4"].levelno == logging.WARNING
    assert lines["message=m3"].levelno == logging.ERROR


def test_bearer_is_resolved_from_the_identity_secret_once(handler, monkeypatch):
    calls = []

    class Control:
        def get_api_key_credential_provider(self, name):
            calls.append(("provider", name))
            return {"apiKeySecretArn": "arn:x:secret"}

    class Secrets:
        def get_secret_value(self, SecretId):
            calls.append(("secret", SecretId))
            return {"SecretString": json.dumps({"api_key": "bearer-123"})}

    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    handler._BEARER.clear()
    assert handler.resolve_bearer(Control(), Secrets(), "launchpad-modelgw") == "bearer-123"
    assert handler.resolve_bearer(Control(), Secrets(), "launchpad-modelgw") == "bearer-123"
    assert calls == [("provider", "launchpad-modelgw"), ("secret", "arn:x:secret")]
    assert handler._secret_to_bearer('{"apiKey": "k"}') == "k"
    assert handler._secret_to_bearer("raw-key") == "raw-key"


def test_resolve_bearer_accepts_the_cn_dict_shaped_secret_arn(handler):
    # in cn-northwest-1 apiKeySecretArn arrives as {"secretArn": ...}
    handler._BEARER.clear()
    arn = "arn:aws-cn:secretsmanager:cn-northwest-1:1:secret:x-AbC"

    class Control:
        def get_api_key_credential_provider(self, name):
            return {"name": name, "apiKeySecretArn": {"secretArn": arn}}

    class Secrets:
        def __init__(self):
            self.calls = []

        def get_secret_value(self, SecretId):  # noqa: N803
            self.calls.append(SecretId)
            assert isinstance(SecretId, str)
            return {"SecretString": '{"apiKey": "bearer-123"}'}

    secrets = Secrets()
    assert handler.resolve_bearer(Control(), secrets, "launchpad-modelgw") == "bearer-123"
    assert secrets.calls == [arn]
    assert handler.secret_arn_of({"apiKeySecretArn": "arn:plain"}) == "arn:plain"
    with pytest.raises(RuntimeError):
        handler.secret_arn_of({"apiKeySecretArn": {"other": 1}})
    handler._BEARER.clear()


# --- job-status writes refresh only at the end -------------------------
class _RefreshRecorder:
    """Wraps a FakeOpenSearch so the `refresh` flag of every `put_doc` on the jobs
    index is recorded alongside the status it wrote."""

    def __init__(self, inner):
        self._inner = inner
        self.job_writes: list[tuple[str, bool]] = []

    def put_doc(self, index, doc_id, doc, refresh=True):
        if index == core.jobs_index("t1"):
            self.job_writes.append((doc.get("status"), refresh))
        return self._inner.put_doc(index, doc_id, doc, refresh=refresh)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_memory_extract_job_status_refreshes_only_on_the_terminal_write(handler):
    """`IN_PROGRESS` is written with `refresh=False` (no forced segment flush on the
    busy node); the terminal `COMPLETED` keeps `refresh=True` so the hub's next poll
    sees it."""
    deps = _deps(handler, ['["likes tea"]', '{"preferences": []}', "Talked about tea."])
    key, _ = _event(deps, "I like tea", "Noted.")
    rec = _RefreshRecorder(deps.opensearch)
    deps = dataclasses.replace(deps, opensearch=rec)
    handler.process_message(_msg(key), deps)
    assert rec.job_writes == [("IN_PROGRESS", False), ("COMPLETED", True)]
    assert handler.NON_TERMINAL_JOB_STATUSES == frozenset({"STARTING", "IN_PROGRESS"})


# ── the embedder follows the message's `embedding` descriptor ──
def _openai_block(dimension=16):
    return {"model_id": "litellm.BAAI/bge-m3", "kind": "openai_compatible",
            "base_url": "https://api.litellm.example/v1", "api_model_name": "BAAI/bge-m3",
            "credential_provider": "launchpad-litellm", "dimension": dimension,
            "max_chars": 100, "provider": "litellm", "catalog_version": 7}


class _FakeControl:
    def __init__(self):
        self.names = []

    def get_api_key_credential_provider(self, *, name):
        self.names.append(name)
        arn = f"arn:aws-cn:secretsmanager:cn-northwest-1:1:secret:{name}"
        return {"apiKeySecretArn": {"secretArn": arn}}


class _FakeSecrets:
    def get_secret_value(self, *, SecretId):
        return {"SecretString": json.dumps({"api_key": f"key-for-{SecretId.rsplit(':', 1)[1]}"})}


def _fake_post(dimension=16):
    seen = []

    def post(url, headers, body):
        seen.append((url, headers, json.loads(body)))
        return json.dumps({"data": [{"embedding": [0.25] * dimension}]}).encode()

    post.seen = seen
    return post


def test_embedder_for_without_a_descriptor_uses_the_test_seam_or_fails(handler):
    deps = _deps(handler, [])
    handler._EMBEDDERS.clear()
    # the hermetic seam: a message without a descriptor embeds with `Deps.embedder`
    assert handler.embedder_for({"kind": "memory_extract"}, deps) is deps.embedder
    assert handler.embedder_for({"embedding": {"model_id": ""}}, deps) is deps.embedder
    # in production there is no seam and nothing built in: the message names no model
    bare = dataclasses.replace(deps, embedder=None)
    with pytest.raises(RuntimeError, match="names no embedding model"):
        handler.embedder_for({"kind": "memory_extract"}, bare)
    # a descriptor of a kind this Lambda cannot serve is refused, never embedded elsewhere
    with pytest.raises(RuntimeError, match="only OpenAI-compatible providers exist"):
        handler.embedder_for({"embedding": {"model_id": "x", "kind": "other"}}, deps)


def test_embedder_for_builds_an_openai_embedder_through_identity_and_secrets(handler):
    deps = _deps(handler, [])
    handler._EMBEDDERS.clear()
    handler._BEARER.clear()
    control, post = _FakeControl(), _fake_post(16)
    deps = dataclasses.replace(deps, control=control, secrets=_FakeSecrets(), http_post=post)
    emb = handler.embedder_for({"embedding": _openai_block()}, deps)
    assert isinstance(emb, handler.OpenAIEmbedder)
    vector = emb.embed("x" * 500)
    assert vector == [0.25] * 16
    assert control.names == ["launchpad-litellm"]  # the descriptor's provider, no other
    url, headers, body = post.seen[0]
    assert url == "https://api.litellm.example/v1/embeddings"
    assert headers["Authorization"] == "Bearer key-for-launchpad-litellm"
    assert body == {"model": "BAAI/bge-m3", "input": "x" * 100}  # max_chars honoured
    # a vector of another length than the descriptor's dimension is refused
    bad = dataclasses.replace(deps, http_post=_fake_post(8))
    handler._EMBEDDERS.clear()
    with pytest.raises(RuntimeError, match="8-dimensional.*declares 16"):
        handler.embedder_for({"embedding": _openai_block()}, bad).embed("x")
    # without the clients an OpenAI-compatible block is a loud error, not a silent fallback
    handler._EMBEDDERS.clear()
    with pytest.raises(RuntimeError, match="Deps.control"):
        handler.embedder_for({"embedding": _openai_block()}, _deps(handler, []))


# ── a size refusal is PERMANENT (shrink once, then FAILED + dropped), never a DLQ ──
def _too_long(operation="InvokeModel"):
    """The size refusal, in the embedding model's own words."""
    return ClientError(
        {"Error": {"Code": "ValidationException",
                   "Message": "Too many input tokens. Max input tokens: 8192, request input "
                              "token count: 9067"},
         "ResponseMetadata": {"HTTPStatusCode": 400}},
        operation,
    )


class LimitedEmbedder(FakeEmbedder):
    """An embedding model's input cap, modelled as a character threshold."""

    def __init__(self, max_chars: int) -> None:
        self.max_chars = max_chars
        self.lengths: list[int] = []

    def embed(self, text: str) -> list[float]:
        self.lengths.append(len(text))
        if len(text) > self.max_chars:
            raise _too_long()
        return super().embed(text)


def _long_turn(deps, chars: int, *, context: int = 0, max_prompt_chars: int):
    """One turn of ``chars`` characters preceded by ``context`` earlier turns of the same size
    in the session; `deps.env` carries the prompt budget."""
    deps.env = {**deps.env, "max_prompt_chars": max_prompt_chars}
    for i in range(context):
        _event(deps, "早" * (chars // 2), "答" * (chars // 2), ts=T0.replace(minute=i))
    return _event(deps, "新" * (chars // 2), "复" * (chars // 2), ts=T0.replace(minute=30))


def test_a_size_refusal_is_permanent_and_the_shared_predicate_does_not_call_it_transient(
    handler,
):
    """`runtime_invoke.is_upstream_transient` answers False for this 400: a size refusal is
    never redelivered as a transient fault. Pinned here so the classification stays explicit."""
    from app.services.strands_eval import runtime_invoke  # the one shared predicate

    exc = _too_long()
    assert handler.is_input_too_long(exc) and handler.is_model_validation_error(exc)
    assert handler._is_transient(exc) is False
    assert runtime_invoke.is_upstream_transient(exc) is False
    assert handler.is_input_too_long(
        RuntimeError("context_length_exceeded: this model's maximum context length is 8192"))
    assert handler.is_input_too_long(_too_long("Converse"))
    throttled = ClientError({"Error": {"Code": "ThrottlingException", "Message": "slow down"}},
                            "InvokeModel")
    assert not handler.is_input_too_long(throttled) and handler._is_transient(throttled)
    other = ClientError({"Error": {"Code": "ValidationException",
                                   "Message": "The provided model identifier is invalid"}},
                        "InvokeModel")
    assert handler.is_model_validation_error(other) and not handler.is_input_too_long(other)


def test_fit_transcript_drops_the_oldest_context_first_then_truncates_the_turn(handler):
    events = [core.turn_event(ACTOR, "s", f"q{i} " + "x" * 90, "a" * 100, T0) for i in range(3)]
    turn = core.turn_event(ACTOR, "s", "final " + "y" * 150, "z" * 150, T0)
    full = handler._transcript([*events, turn])
    same, fit = handler.fit_transcript(events, turn, len(full))
    assert same == full and fit == {"context_events": 3, "dropped": 0, "truncated": False,
                                    "chars": len(full)}
    two, fit = handler.fit_transcript(events, turn, len(full) - 1)
    assert fit["dropped"] == 1 and fit["context_events"] == 2 and not fit["truncated"]
    assert two.startswith("USER: q1 ") and two.endswith("z" * 150)  # the OLDEST went first
    only, fit = handler.fit_transcript(events, turn, 200)
    assert fit == {"context_events": 0, "dropped": 3, "truncated": True, "chars": 200}
    assert only.startswith("USER: final ") and only.endswith("[… truncated]")


def test_the_transcript_is_fitted_to_the_budget_before_any_model_call(handler):
    """`CONTEXT_EVENTS` + the new turn never go to the embedder whole: the budget applies
    first — the embedder never sees more than `max_prompt_chars` characters."""
    deps = _deps(handler, ['["A"]', "[]", "s"])
    embedder = LimitedEmbedder(max_chars=10_000)
    deps = dataclasses.replace(deps, embedder=embedder, chat=FakeChat(['["A"]', "[]", "s"]))
    key, _ = _long_turn(deps, 1200, context=3, max_prompt_chars=3000)
    out = handler.process_message(_msg(key), deps)
    assert out["status"] == "COMPLETED"
    # the two candidate embeddings (facts, preferences) saw the fitted transcript only
    assert all(length <= 3000 for length in embedder.lengths[:2]), embedder.lengths
    for call in deps.chat.converse_calls:
        assert len(call["messages"][0]["content"][0]["text"]) < 3000 + 400  # + EXISTING prefix
    job = deps.opensearch.get_doc(core.jobs_index("t1"), out["job_id"])
    assert job["status"] == "COMPLETED"
    assert any("prompt fitted to 3000 chars" in w and "context event(s) dropped" in w
               for w in job["warnings"]), job["warnings"]


def test_a_size_refusal_shrinks_the_prompt_once_and_the_extraction_completes(handler):
    """The budget is a character estimate; a refusal that still gets through is retried ONCE
    with every context event dropped and the turn halved — the same call, then the rest of the
    extraction on the shrunk transcript."""
    deps = _deps(handler, ['["A"]', "[]", "s"])
    embedder = LimitedEmbedder(max_chars=5000)  # the "model" refuses above this
    deps = dataclasses.replace(deps, embedder=embedder, chat=FakeChat(['["A"]', "[]", "s"]))
    # ≈9000 chars: within the budget, above the "model's" cap
    key, _ = _long_turn(deps, 3000, context=2, max_prompt_chars=20_000)
    out = handler.process_message(_msg(key), deps)
    assert out["status"] == "COMPLETED", out
    assert embedder.lengths[0] > 5000 and embedder.lengths[1] <= 4500  # refused, then shrunk
    assert all(length <= 4500 for length in embedder.lengths[1:3])  # the next call stays shrunk
    job = deps.opensearch.get_doc(core.jobs_index("t1"), out["job_id"])
    assert job["status"] == "COMPLETED" and "failure_code" not in job
    assert any("refused the prompt size" in w and "retried once" in w for w in job["warnings"])


def test_a_size_refusal_after_the_shrink_is_failed_with_the_reason_and_dropped_not_retried(
    handler, monkeypatch, caplog,
):
    """Not `outcome=retry … ValidationException … Too many input tokens` on every receive
    until the DLQ (4 receives), the extraction silently lost, but FAILED `failure_code:
    input_too_long` with the model's reason, the message acknowledged (`outcome=dropped`,
    no batchItemFailures), one WARNING line."""
    deps = _deps(handler, ['["A"]', "[]", "s"])
    embedder = LimitedEmbedder(max_chars=100)  # refuses even the shrunk prompt
    deps = dataclasses.replace(deps, embedder=embedder, chat=FakeChat(['["A"]', "[]", "s"]))
    key, _ = _long_turn(deps, 3000, context=2, max_prompt_chars=20_000)
    monkeypatch.setattr(handler, "default_deps", lambda: deps)
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    event = _sent(monkeypatch, deps, {
        "Records": [{"messageId": "m1", "body": json.dumps(_msg(key))}]})
    assert handler.lambda_handler(event, None) == {"batchItemFailures": []}  # acked, not retried
    assert len(embedder.lengths) == 2  # the call, the one shrunk retry — nothing more
    job = deps.opensearch.get_doc(core.jobs_index("t1"), handler.message_job_id(_msg(key)))
    assert job["status"] == "FAILED" and job["failure_code"] == "input_too_long"
    assert job["failure_reason"].startswith("input_too_long: ClientError: ")
    assert "Too many input tokens" in job["failure_reason"]
    assert any("retried once" in w for w in job["warnings"])
    outcome_lines = [r for r in caplog.records if r.getMessage().startswith("message=m1")]
    assert len(outcome_lines) == 1 and outcome_lines[0].levelno == logging.WARNING
    assert "outcome=dropped" in outcome_lines[0].getMessage()
    assert "input_too_long" in outcome_lines[0].getMessage()
    assert deps.opensearch.indices[core.memory_index("t1")] == {}  # nothing half-written


def test_a_size_refusal_from_the_extraction_model_is_shrunk_too(handler):
    """The extraction call shares the prompt: its refusal shrinks once as well."""

    class RefusingChat(FakeChat):
        def __init__(self, outputs, max_chars):
            super().__init__(outputs)
            self.max_chars = max_chars
            self.lengths: list[int] = []

        def converse_text(self, system, user):
            self.lengths.append(len(user))
            if len(user) > self.max_chars:
                raise _too_long("chat")
            return super().converse_text(system, user)

    deps = _deps(handler, [])
    chat = RefusingChat(['["A"]', "[]", "s"], max_chars=5000)
    deps = dataclasses.replace(deps, chat=chat)
    key, _ = _long_turn(deps, 3000, context=2, max_prompt_chars=20_000)
    out = handler.process_message(_msg(key, merge=NO_ROLL), deps)
    assert out["status"] == "COMPLETED", out
    assert chat.lengths[0] > 5000 and all(length <= 5000 for length in chat.lengths[1:])
    assert len(chat.converse_calls) == 3  # facts, preferences, summary — all on the shrunk text


def test_another_model_validation_error_is_failed_and_redelivered_not_dropped(
        handler, monkeypatch, caplog):
    """A 400 the request caused that is not about size (an invalid model id, a capability
    the catalog row got wrong) is FAILED `failure_code: model_validation` for the hub and is
    not acknowledged — the message would vanish with nothing but the jobs row saying so. The
    receive is reported as a batch item failure (SQS redelivers; the DLQ after
    maxReceiveCount) and ONE structured WARNING line says
    `outcome=failed_permanent reason=model_validation model=<id>` + text."""

    class InvalidModel(FakeEmbedder):
        def embed(self, text):
            raise ClientError({"Error": {"Code": "ValidationException",
                                         "Message": "The provided model identifier is invalid"}},
                              "InvokeModel")

    deps = _deps(handler, ['["A"]', "[]", "s"])
    deps = dataclasses.replace(deps, embedder=InvalidModel())
    key, _ = _event(deps, "hello", "hi")
    monkeypatch.setattr(handler, "default_deps", lambda: deps)
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    event = _sent(monkeypatch, deps, {
        "Records": [{"messageId": "m1", "body": json.dumps(_msg(key))}]})
    assert handler.lambda_handler(event, None) == {
        "batchItemFailures": [{"itemIdentifier": "m1"}]}  # redelivered, never acked
    job = deps.opensearch.get_doc(core.jobs_index("t1"), handler.message_job_id(_msg(key)))
    assert job["status"] == "FAILED" and job["failure_code"] == "model_validation"
    assert "model identifier is invalid" in job["failure_reason"]
    lines = [r for r in caplog.records if "outcome=" in r.getMessage()]
    assert len(lines) == 1 and lines[0].levelno == logging.WARNING
    text = lines[0].getMessage()
    assert "outcome=failed_permanent" in text and "reason=model_validation" in text
    assert "model=modelgw.glm-5.3" in text and "model identifier is invalid" in text
    assert not any("outcome=dropped" in r.getMessage() for r in caplog.records)
    # the class is a redelivery for the handler's batch report
    assert issubclass(handler.ModelValidationFailure, handler.RetryableError)
    with pytest.raises(handler.ModelValidationFailure) as info:
        handler.process_message(_msg(key), deps)
    assert info.value.model == "modelgw.glm-5.3"


# ── a read timeout as urllib3 raises it (the extraction model's stopped reads below) ──
class _Pool:
    def __str__(self) -> str:  # what urllib3 prints — the domain host, which must stay off records
        return "HTTPSConnectionPool(host='search-lp-memory.cn-northwest-1.example', port=443)"


def _read_timeout():
    import urllib3

    return urllib3.exceptions.ReadTimeoutError(_Pool(), "/_bulk",
                                               "Read timed out. (read timeout=30.0)")


# ── the message's `extract_model` block picks the extraction model ───────────────
def _extract_block(**over):
    block = {"model_id": "modelgw.kimi-k3", "kind": "openai_compatible",
             "base_url": "https://model-gateway.example/v1", "api_model_name": "kimi-k3",
             "credential_provider": "launchpad-modelgw", "provider": "modelgw",
             "catalog_version": 7}
    block.update(over)
    return block


def test_the_extraction_model_comes_from_the_message_block_and_nothing_is_built_in(handler):
    # the hermetic seam: a message without a block extracts with `Deps.chat`
    deps = _deps(handler, ['["A"]', "[]", "s"])
    key, _ = _event(deps, "I like tea", "noted")
    assert handler.process_message(_msg(key), deps)["status"] == "COMPLETED"
    assert {c["modelId"] for c in deps.chat.converse_calls} == {"modelgw.glm-5.3"}
    assert handler.chat_model_for({"extract_model": {"kind": "openai_compatible"}}, deps) is (
        deps.chat)  # a block without a model id is no block
    # in production there is no seam and no model variable in the environment: a message
    # without a block names no model and says where one is chosen
    bare = dataclasses.replace(deps, chat=None)
    with pytest.raises(RuntimeError, match="names no extraction model") as info:
        handler.chat_model_for(_msg(key), bare)
    assert "Model roles" in str(info.value)
    # a block of a kind this Lambda cannot serve is refused, never sent somewhere else
    with pytest.raises(RuntimeError, match="only OpenAI-compatible providers exist"):
        handler.chat_model_for({"extract_model": _extract_block(kind="other")}, deps)


def test_an_openai_compatible_extraction_row_goes_through_its_own_provider(handler):
    class ChatPost:
        def __init__(self):
            self.seen = []
            self.replies = ['["User likes tea"]', "[]", "Talked about tea."]

        def __call__(self, url, headers, body):
            self.seen.append((url, headers, json.loads(body)))
            return json.dumps({"choices": [{"message": {
                "role": "assistant", "content": self.replies.pop(0)}}]}).encode()

    handler._CHATS.clear()
    handler._BEARER.clear()
    deps = _deps(handler, [])
    control, post = _FakeControl(), ChatPost()
    deps = dataclasses.replace(deps, control=control, secrets=_FakeSecrets(), http_post=post)
    key, _ = _event(deps, "I like tea", "noted")
    block = _extract_block(model_id="litellm/deepseek-v4", kind="openai_compatible",
                           base_url="https://api.litellm.example/v1",
                           api_model_name="deepseek-ai/DeepSeek-V4",
                           credential_provider="launchpad-litellm", provider="litellm",
                           temperature=True)  # the row takes the field
    out = handler.process_message({**_msg(key, merge=NO_ROLL), "extract_model": block}, deps)
    assert out["status"] == "COMPLETED" and out["counts"]["facts"] == 1
    assert deps.chat.converse_calls == []  # the seam's chat is never consulted for it
    assert control.names == ["launchpad-litellm"]
    urls = {u for u, _, _ in post.seen}
    assert urls == {"https://api.litellm.example/v1/chat/completions"}
    _, headers, body = post.seen[0]
    assert headers["Authorization"] == "Bearer key-for-launchpad-litellm"
    assert body["model"] == "deepseek-ai/DeepSeek-V4" and body["temperature"] == 0
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    # cached per block for the container's life; the clients are required
    assert handler.chat_model_for({"extract_model": block}, deps) is handler.chat_model_for(
        {"extract_model": block}, deps)
    handler._CHATS.clear()
    with pytest.raises(RuntimeError, match="Deps.control"):
        handler.chat_model_for({"extract_model": block}, _deps(handler, []))


def test_a_size_refusal_is_retried_once_on_a_shrunk_prompt(handler):
    """The size-refusal handling wraps whichever chat the message resolved to."""

    class RefusingOnce(FakeChat):
        refused = False

        def converse_text(self, system, user):
            if not self.refused:
                self.refused = True
                raise _too_long("chat")
            return super().converse_text(system, user)

    deps = _deps(handler, [])
    deps = dataclasses.replace(deps, chat=RefusingOnce(['["A"]', "[]", "s"]))
    key, _ = _event(deps, "I like tea", "noted")
    out = handler.process_message(_msg(key), deps)
    assert out["status"] == "COMPLETED"
    job = deps.opensearch.get_doc(core.jobs_index("t1"), out["job_id"])
    assert any("retried once" in w for w in job["warnings"])


# ── `temperature` is sent only when the block says the row takes it ──
def _temperature_rejected(operation="Converse"):
    """A `ClientError`-shaped refusal for a model that takes no `temperature` (Kimi K3)."""
    return ClientError(
        {"Error": {"Code": "ValidationException",
                   "Message": "This model doesn't support the temperature field. Remove "
                              "temperature and try again."},
         "ResponseMetadata": {"HTTPStatusCode": 400}},
        operation,
    )


def _openai_reply(text="[]"):
    return json.dumps({"choices": [{"finish_reason": "stop",
                                    "message": {"content": text}}]}).encode()


def _openai_400(url, text):
    from urllib.error import HTTPError as UrlHTTPError

    return UrlHTTPError(url, 400, "Bad Request", {}, BytesIO(json.dumps(
        {"error": {"message": text, "type": "invalid_request_error"}}).encode()))


def test_openai_chat_sends_temperature_only_when_the_block_says_so(handler):
    for temperature, expected in ((True, True), (False, False), (None, False)):
        seen = []

        def post(url, headers, body, seen=seen):
            seen.append(json.loads(body))
            return _openai_reply()

        kwargs = {} if temperature is None else {"temperature": temperature}
        chat = handler.OpenAIChat(base_url="https://example.invalid", api_key="test",
                                  api_model_name="model", post=post, **kwargs)
        assert chat.converse_text("system", "user") == "[]"
        assert ("temperature" in seen[0]) is expected, (temperature, seen)
        assert seen[0]["max_tokens"] == 2048 and seen[0]["model"] == "model"
    # through chat_model_for: the block's capability reaches the cached client
    handler._CHATS.clear()
    handler._BEARER.clear()
    deps = dataclasses.replace(_deps(handler, []), control=_FakeControl(), secrets=_FakeSecrets(),
                               http_post=lambda *a: _openai_reply())
    block = _extract_block(model_id="litellm/deepseek-v4", kind="openai_compatible",
                           base_url="https://api.litellm.example/v1",
                           api_model_name="deepseek-ai/DeepSeek-V4",
                           credential_provider="launchpad-litellm", provider="litellm")
    assert handler.chat_model_for({"extract_model": block}, deps).temperature is False
    assert handler.chat_model_for({"extract_model": {**block, "temperature": True}},
                                  deps).temperature is True
    handler._CHATS.clear()


def test_the_temperature_retry_happens_exactly_once_before_classification(handler):
    """A model that refuses even the retry: two calls (with, then without the field), then the
    400 is classified like any other — `model_validation`, FAILED and redelivered,
    with the model named."""
    import io
    import urllib.error

    seen: list[bool] = []

    def post(url, headers, body):
        seen.append("temperature" in json.loads(body))
        raise urllib.error.HTTPError(url, 400, "Bad Request", {}, io.BytesIO(
            b'{"error": {"message": "This model does not support the temperature field"}}'))

    deps = _deps(handler, [])
    chat = handler.OpenAIChat(base_url="https://gateway.invalid/v1", api_key="test",
                              api_model_name="kimi-k3", post=post, temperature=True)
    deps = dataclasses.replace(deps, chat=chat)
    key, _ = _event(deps, "I like tea", "noted")
    with pytest.raises(handler.ModelValidationFailure) as info:
        handler.process_message(_msg(key, merge=NO_ROLL), deps)
    assert seen == [True, False]
    assert info.value.model == "kimi-k3" and "400" in str(info.value)
    job = deps.opensearch.get_doc(core.jobs_index("t1"), handler.message_job_id(_msg(key)))
    assert job["status"] == "FAILED" and job["failure_code"] == "model_validation"


def test_an_openai_400_naming_temperature_is_retried_once_without_it(handler):
    seen = []

    def post(url, headers, body):
        payload = json.loads(body)
        seen.append(payload)
        if "temperature" in payload:
            raise _openai_400(url, "Unsupported parameter: 'temperature' is not supported "
                                   "with this model.")
        return _openai_reply()

    chat = handler.OpenAIChat(base_url="https://example.invalid", api_key="test",
                              api_model_name="model", post=post, temperature=True)
    assert chat.converse_text("system", "user") == "[]"
    assert [("temperature" in p) for p in seen] == [True, False]
    assert chat.temperature is False  # remembered for the container's life
    assert chat.converse_text("system", "user") == "[]"
    assert len(seen) == 3 and "temperature" not in seen[2]


def test_a_400_not_about_temperature_is_not_retried_and_the_size_classifier_reads_the_body(
        handler):
    """The temperature check must not eat the HTTP body the size classifier reads next
    (`_error_text` puts it back), and a size / other 400 is never retried without the field."""
    from urllib.error import HTTPError as UrlHTTPError

    size = _openai_400("u", "This model's maximum context length is 8192 tokens "
                            "(context_length_exceeded)")
    assert handler.is_temperature_rejection(size) is False
    assert handler.is_input_too_long(size) is True  # the body was put back after the first read
    temp = _openai_400("u", "Unsupported parameter: 'temperature'")
    assert handler.is_temperature_rejection(temp) is True
    assert handler.is_temperature_rejection(temp) is True  # re-readable
    assert handler.is_model_validation_error(temp) is True  # still the permanent class
    assert handler.is_temperature_rejection(
        UrlHTTPError("u", 422, "x", {}, BytesIO(b"temperature"))) is False  # 400 only
    assert handler.is_temperature_rejection(_temperature_rejected()) is True
    assert handler.is_temperature_rejection(_too_long("Converse")) is False
    assert handler.is_temperature_rejection(RuntimeError("temperature")) is False
    calls = []

    def post(url, headers, body):
        calls.append(json.loads(body))
        raise _openai_400(url, "This model's maximum context length is 8192 tokens")

    chat = handler.OpenAIChat(base_url="https://example.invalid", api_key="test",
                              api_model_name="model", post=post, temperature=True)
    with pytest.raises(UrlHTTPError):
        chat.converse_text("system", "user")
    assert len(calls) == 1 and chat.temperature is True  # not a temperature refusal: no retry


# ── model resolution inside the bookkeeping; OpenAI 4xx is permanent ───────
class _RefusingControl:
    def get_api_key_credential_provider(self, name):
        raise ClientError({"Error": {"Code": "ResourceNotFoundException",
                                     "Message": f"{name} does not exist"}},
                          "GetApiKeyCredentialProvider")


def test_an_unresolvable_embedding_row_fails_the_memory_job_with_a_readable_reason(
    handler, monkeypatch, caplog,
):
    handler._EMBEDDERS.clear()
    handler._BEARER.clear()
    deps = _deps(handler, ['["A"]', "[]", "s"])
    deps = dataclasses.replace(deps, control=_RefusingControl(), secrets=_FakeSecrets())
    key, _ = _event(deps, "hello", "hi")
    body = {**_msg(key), "embedding": _openai_block()}
    monkeypatch.setattr(handler, "default_deps", lambda: deps)
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    block = _openai_block()
    event = _sent(monkeypatch, deps, {"Records": [{"messageId": "m1", "body": json.dumps(body)}]},
                  providers=((block["credential_provider"], block["base_url"]),))
    assert handler.lambda_handler(event, None) == {"batchItemFailures": []}  # dropped, not DLQ
    job = deps.opensearch.get_doc(core.jobs_index("t1"), handler.message_job_id(body))
    assert job["status"] == "FAILED" and job["failure_code"] == "model_resolution"
    assert job["failure_reason"].startswith("model_resolution: ClientError: ")
    assert "ResourceNotFoundException" in job["failure_reason"]
    assert any("outcome=dropped" in r.getMessage() for r in caplog.records)


def test_an_openai_compatible_4xx_is_a_permanent_validation_error(handler):
    from urllib.error import HTTPError as UrlHTTPError

    def refused(url, headers, body):
        raise UrlHTTPError(url, 400, "Bad Request", {}, None)

    handler._CHATS.clear()
    handler._BEARER.clear()
    deps = _deps(handler, [])
    deps = dataclasses.replace(deps, control=_FakeControl(), secrets=_FakeSecrets(),
                               http_post=refused)
    key, _ = _event(deps, "I like tea", "noted")
    block = _extract_block(model_id="litellm/deepseek-v4", kind="openai_compatible",
                           base_url="https://api.litellm.example/v1",
                           api_model_name="deepseek-ai/DeepSeek-V4",
                           credential_provider="launchpad-litellm", provider="litellm")
    with pytest.raises(handler.ModelValidationFailure) as info:  # redelivered
        handler.process_message({**_msg(key), "extract_model": block}, deps)
    assert info.value.model == "deepseek-ai/DeepSeek-V4"
    job = deps.opensearch.get_doc(core.jobs_index("t1"), handler.message_job_id(_msg(key)))
    assert job["status"] == "FAILED" and job["failure_code"] == "model_validation"
    assert handler._is_transient(UrlHTTPError("u", 429, "slow", {}, None)) is True
    assert handler._is_transient(UrlHTTPError("u", 400, "bad", {}, None)) is False
    assert handler.is_model_validation_error(UrlHTTPError("u", 422, "bad", {}, None)) is True


# ── a 401 / 403 from an OpenAI-compatible provider re-resolves the key once ────────
class _RotatingSecrets:
    """`key-v1` on the first read, `key-v2` afterwards — the key rotated after it was cached."""

    def __init__(self):
        self.reads = 0

    def get_secret_value(self, *, SecretId):
        self.reads += 1
        return {"SecretString": json.dumps({"api_key": "key-v1" if self.reads == 1 else "key-v2"})}


def _refusing_post(accept: str, reply_factory):
    from urllib.error import HTTPError as UrlHTTPError

    attempts = []

    def post(url, headers, body):
        attempts.append(headers["Authorization"])
        if headers["Authorization"] != f"Bearer {accept}":
            raise UrlHTTPError(url, 401, "Unauthorized", {}, None)
        return reply_factory()

    post.attempts = attempts
    return post


def test_a_401_from_the_embedding_provider_re_resolves_the_key_once_and_the_sync_goes_on(handler):
    handler._EMBEDDERS.clear()
    handler._BEARER.clear()
    control, secrets = _FakeControl(), _RotatingSecrets()
    post = _refusing_post("key-v2", lambda: json.dumps(
        {"data": [{"embedding": [0.25] * 16}]}).encode())
    deps = _deps(handler, [])
    deps = dataclasses.replace(deps, control=control, secrets=secrets, http_post=post)
    emb = handler.embedder_for({"embedding": _openai_block()}, deps)
    assert emb.embed("hello") == [0.25] * 16
    assert post.attempts == ["Bearer key-v1", "Bearer key-v2"]  # refused once, healed
    assert control.names == ["launchpad-litellm"] * 2 and secrets.reads == 2
    assert handler._BEARER["launchpad-litellm"] == "key-v2"
    assert emb.embed("again") == [0.25] * 16 and post.attempts[-1] == "Bearer key-v2"  # kept
    assert len(post.attempts) == 3


def test_a_401_that_survives_the_re_resolution_is_permanent(handler):
    handler._CHATS.clear()
    handler._BEARER.clear()
    control, secrets = _FakeControl(), _RotatingSecrets()
    post = _refusing_post("never-accepted", lambda: b"{}")
    deps = _deps(handler, [])
    deps = dataclasses.replace(deps, control=control, secrets=secrets, http_post=post)
    key, _ = _event(deps, "I like tea", "noted")
    block = _extract_block(model_id="litellm/deepseek-v4", kind="openai_compatible",
                           base_url="https://api.litellm.example/v1",
                           api_model_name="deepseek-ai/DeepSeek-V4",
                           credential_provider="launchpad-litellm", provider="litellm")
    with pytest.raises(handler.ModelValidationFailure):  # FAILED + redelivered
        handler.process_message({**_msg(key), "extract_model": block}, deps)
    assert post.attempts == ["Bearer key-v1", "Bearer key-v2"]  # exactly one re-resolution
    job = deps.opensearch.get_doc(core.jobs_index("t1"), handler.message_job_id(_msg(key)))
    assert job["status"] == "FAILED" and job["failure_code"] == "model_validation"


def test_a_401_from_the_extraction_provider_heals_mid_extraction(handler):
    handler._CHATS.clear()
    handler._BEARER.clear()
    control, secrets = _FakeControl(), _RotatingSecrets()
    replies = ['["User likes tea"]', "[]", "Talked about tea."]
    post = _refusing_post("key-v2", lambda: json.dumps({"choices": [{"message": {
        "role": "assistant", "content": replies.pop(0)}}]}).encode())
    deps = _deps(handler, [])
    deps = dataclasses.replace(deps, control=control, secrets=secrets, http_post=post)
    key, _ = _event(deps, "I like tea", "noted")
    block = _extract_block(model_id="litellm/deepseek-v4", kind="openai_compatible",
                           base_url="https://api.litellm.example/v1",
                           api_model_name="deepseek-ai/DeepSeek-V4",
                           credential_provider="launchpad-litellm", provider="litellm")
    out = handler.process_message({**_msg(key, merge=NO_ROLL), "extract_model": block}, deps)
    assert out["status"] == "COMPLETED" and out["counts"]["facts"] == 1
    assert post.attempts[:2] == ["Bearer key-v1", "Bearer key-v2"]
    assert all(a == "Bearer key-v2" for a in post.attempts[1:]) and len(post.attempts) == 4


class _StoppedModel:
    """A scripted extraction chat — `handler.OpenAIChat` over a fake transport: each scripted
    ``(finish_reason, text)`` (or exception) answers one `POST …/chat/completions`; `.calls`
    are the request bodies, `.chat` goes into `Deps.chat`."""

    def __init__(self, handler, responses):
        self.responses = iter(responses)
        self.calls = []
        self.chat = handler.OpenAIChat(base_url="https://gateway.invalid/v1", api_key="test",
                                       api_model_name="model", post=self._post)

    def _post(self, url, headers, body):
        self.calls.append(json.loads(body))
        response = next(self.responses)
        if isinstance(response, Exception):
            raise response
        stop, text = response
        return json.dumps({"choices": [{"finish_reason": stop, "message": {"content": text}}],
                           "usage": {"completion_tokens": 17}}).encode()


def test_truncated_model_read_retries_once_before_applying_any_ops(handler, caplog):
    deps = _deps(handler, [])
    # Even valid JSON returned with max_tokens is incomplete and must never be applied.
    model = _StoppedModel(handler, [
        ("max_tokens", '["do not store the truncated draft"]'),
        ("end_turn", '["User likes green tea"]'),
        ("max_tokens", ""),
        ("end_turn", '[{"preference":"email first","category":"contact"}]'),
        ("end_turn", "A conversation about tea."),
    ])
    deps = dataclasses.replace(deps, chat=model.chat)
    key, _ = _event(deps, "I like tea. Email me first.", "Noted.")
    with caplog.at_level(logging.INFO, logger=handler.logger.name):
        result = handler.process_message(_msg(key, merge=NO_ROLL), deps)
    assert result["counts"]["facts"] == result["counts"]["preferences"] == 1
    assert [c["max_tokens"] for c in model.calls] == [
        2048, 8192, 2048, 8192, 2048,
    ]
    docs = deps.opensearch.indices[core.memory_index("t1")]
    assert len(docs) == 3
    assert "truncated draft" not in json.dumps(docs)
    assert "green tea" not in caplog.text
    assert "stop_reason=max_tokens" in caplog.text and "max_tokens=8192" in caplog.text
    before = json.dumps(docs, sort_keys=True)
    assert handler.process_message(_msg(key, merge=NO_ROLL), deps)["skipped"] == "already completed"
    assert len(model.calls) == 5 and json.dumps(docs, sort_keys=True) == before


def test_persistent_truncation_marks_retryable_failure_without_ops(handler, monkeypatch):
    deps = _deps(handler, [])
    model = _StoppedModel(handler, [
        ("end_turn", '["User likes tea"]'),
        ("max_tokens", '[{"preference":"partial","category":"contact"}]'),
        ("max_tokens", '[{"preference":"still partial","category":"contact"}]'),
    ])
    deps = dataclasses.replace(deps, chat=model.chat)
    key, _ = _event(deps, "Tea and email", "Noted")
    monkeypatch.setattr(handler, "default_deps", lambda: deps)
    result = handler.lambda_handler(_sent(monkeypatch, deps, {"Records": [
        {"messageId": "one", "body": json.dumps(_msg(key))}
    ]}), None)
    assert result == {"batchItemFailures": [{"itemIdentifier": "one"}]}
    assert not deps.opensearch.indices[core.memory_index("t1")]
    job = deps.opensearch.get_doc(core.jobs_index("t1"), handler.message_job_id(_msg(key)))
    assert job["status"] == "FAILED" and job["failure_code"] == "model_output_truncated"
    assert "8192" in job["failure_reason"] and "partial" not in job["failure_reason"]
    assert len(model.calls) == 3


@pytest.mark.parametrize("stop,text", [("end_turn", "not JSON"), ("guardrail_intervened", "")])
def test_nontruncated_parse_failure_keeps_local_warning_without_retry(handler, stop, text):
    deps = _deps(handler, [])
    model = _StoppedModel(handler, [
        ("end_turn", '["User likes tea"]'), (stop, text), ("end_turn", "Tea conversation"),
    ])
    deps = dataclasses.replace(deps, chat=model.chat)
    key, _ = _event(deps, "Tea", "Noted")
    out = handler.process_message(_msg(key, merge=NO_ROLL), deps)
    assert out["status"] == "COMPLETED" and out["counts"]["facts"] == 1
    assert out["counts"]["preferences"] == 0 and len(model.calls) == 3
    job = deps.opensearch.get_doc(core.jobs_index("t1"), out["job_id"])
    assert job["warnings"] == ["user_preference: unparseable model output"]


def test_deadline_refuses_retry_and_records_job_request_correlation(handler, monkeypatch, caplog):
    deps = _deps(handler, [])
    model = _StoppedModel(handler, [("max_tokens", "")])
    deps = dataclasses.replace(deps, chat=model.chat)
    key, _ = _event(deps, "Tea", "Noted")
    monkeypatch.setattr(handler, "default_deps", lambda: deps)

    class Context:
        aws_request_id = "request-123"

        def get_remaining_time_in_millis(self):
            return 200_000 if not model.calls else 95_000

    with caplog.at_level(logging.INFO, logger=handler.logger.name):
        result = handler.lambda_handler(_sent(monkeypatch, deps, {"Records": [
            {"messageId": "one", "body": json.dumps(_msg(key))}
        ]}), Context())
    assert result == {"batchItemFailures": [{"itemIdentifier": "one"}]}
    assert len(model.calls) == 1 and not deps.opensearch.indices[core.memory_index("t1")]
    job = deps.opensearch.get_doc(core.jobs_index("t1"), handler.message_job_id(_msg(key)))
    assert job["status"] == "FAILED" and job["failure_code"] == "extraction_deadline"
    assert "request_id=request-123" in caplog.text and job["job_id"] in caplog.text
    assert handler._remaining_seconds.get() is None  # no warm-container budget leakage


def test_optional_model_budget_failure_keeps_completed_core(handler, monkeypatch):
    deps = _deps(handler, ['["User likes tea"]', "[]", "Tea conversation"])
    key, _ = _event(deps, "Tea", "Noted")

    def exhausted(*args):
        raise handler.ExtractionDeadlineError("insufficient optional budget")

    monkeypatch.setattr(handler, "_consolidate", exhausted)
    monkeypatch.setattr(handler, "_roll_actor_summary", exhausted)
    result = handler.process_message(_msg(key), deps)
    assert result["status"] == "COMPLETED" and result["counts"]["facts"] == 1
    job = deps.opensearch.get_doc(core.jobs_index("t1"), result["job_id"])
    assert len(job["warnings"]) == 3 and all("skipped" in w for w in job["warnings"])


def test_read_timeout_is_not_retried_by_output_budget_loop(handler):
    model = _StoppedModel(handler, [_read_timeout()])
    with pytest.raises(type(_read_timeout())):
        model.chat.converse_text("system", "user")
    assert len(model.calls) == 1


def test_openai_output_length_uses_same_bounded_retry(handler):
    calls = []

    def post(url, headers, body):
        calls.append(json.loads(body)["max_tokens"])
        return json.dumps({"choices": [{
            "finish_reason": "length" if len(calls) == 1 else "stop",
            "message": {"content": "" if len(calls) == 1 else "[]"},
        }]}).encode()

    chat = handler.OpenAIChat(base_url="https://example.invalid", api_key="test",
                              api_model_name="model", post=post)
    assert chat.converse_text("system", "user") == "[]" and calls == [2048, 8192]


def test_transport_timeout_still_logs_safe_request_budget(handler, monkeypatch, caplog):
    monkeypatch.setenv(handler.MODEL_READ_TIMEOUT_ENV, "120")
    model = _StoppedModel(handler, [_read_timeout()])
    with caplog.at_level(logging.INFO, logger=handler.logger.name):
        with pytest.raises(Exception) as error:
            model.chat.converse_text("private-system", "private-user")
    assert type(error.value).__name__ == "ReadTimeoutError"
    lines = [record.getMessage() for record in caplog.records]
    assert any("model_request model=model attempt=1 max_tokens=2048 "
               "read_timeout_seconds=120.0" in line for line in lines)
    assert all("private-" not in line for line in lines)
    assert not any("model_response" in line for line in lines)


@pytest.mark.parametrize("remaining", [0, 90, 95, 95.99])
def test_no_model_request_when_even_one_second_read_cannot_fit(handler, monkeypatch, remaining):
    monkeypatch.setenv(handler.MODEL_READ_TIMEOUT_ENV, "120")
    model = _StoppedModel(handler, [])
    token = handler._remaining_seconds.set(lambda: remaining)
    try:
        with pytest.raises(handler.ExtractionDeadlineError):
            model.chat.converse_text("system", "user")
    finally:
        handler._remaining_seconds.reset(token)
    assert model.calls == []


@pytest.mark.parametrize("configured", ["1", "90", "120"])
def test_no_context_still_has_a_bounded_configured_read(handler, monkeypatch, configured):
    monkeypatch.setenv(handler.MODEL_READ_TIMEOUT_ENV, configured)
    assert handler._remaining_seconds.get() is None
    assert handler._model_read_timeout() == float(configured)


@pytest.mark.parametrize("configured", ["0", "-1", "121", "nan", "inf", "bad"])
def test_invalid_model_read_configuration_is_rejected(handler, monkeypatch, configured):
    monkeypatch.setenv(handler.MODEL_READ_TIMEOUT_ENV, configured)
    with pytest.raises(ValueError):
        handler._model_read_timeout()


def test_compatible_model_transport_clips_read_and_rechecks_after_reauth(handler, monkeypatch):
    monkeypatch.setenv(handler.MODEL_READ_TIMEOUT_ENV, "120")
    state = {"remaining": 150.0}
    windows = []
    closed = []

    class Pool:
        def request(self, method, url, **kwargs):
            timeout = kwargs["timeout"]
            assert kwargs["retries"] is False and timeout.connect_timeout == 5
            windows.append(timeout.read_timeout)
            status = 401 if len(windows) == 1 else 200
            state["remaining"] = 110.0
            body = json.dumps({"choices": [{
                "finish_reason": "stop", "message": {"content": "[]"},
            }]}).encode()
            return type("Response", (), {"status": status, "headers": {}, "data": body})()

        def clear(self):
            closed.append(True)

    monkeypatch.setattr(handler.urllib3, "PoolManager", Pool)
    token = handler._remaining_seconds.set(lambda: state["remaining"])
    try:
        model = handler.OpenAIChat(
            base_url="https://example.invalid", api_key="test", api_model_name="model",
            refresh_key=lambda: "renewed-test-key",
        )
        assert model.converse_text("system", "user") == "[]"
    finally:
        handler._remaining_seconds.reset(token)
    assert windows == [55.0, 15.0] and len(closed) == 2
