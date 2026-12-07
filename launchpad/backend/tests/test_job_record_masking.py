"""A job's record never carries a secret this process knows, whichever job wrote it.

`Job.log`, `Job.error` and `Agent.error` are read by every member
(`GET /api/jobs/{id}`, the agent's page), and their text is often somebody else's: a tool's
output, an AWS error, a library's exception. The deploy pipeline, the workspace bootstrap,
the knowledge-base cleanup, the delete job and the evaluation pipeline's jobs all write
these columns. The mask is a property of the columns (`core/masked_columns.py`; the whole
list: `tests/test_masked_columns.py`), so a job kind cannot forget it; the stage details
those jobs keep in JSON are masked by their writers.
"""

import pytest

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.ledger import Agent, Job

SECRET = "aws-secret-access-key-0123456789"
SAID = f"AccessDenied: the request signed with {SECRET} was refused"
MASKED = "AccessDenied: the request signed with [redacted] was refused"


@pytest.fixture(autouse=True)
def a_secret_of_the_process(monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", SECRET)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _job(job_type: str = "probe", **fields) -> str:
    db = SessionLocal()
    try:
        job = Job(workspace_id=DEFAULT_WORKSPACE_ID, type=job_type, status="running", **fields)
        db.add(job)
        db.commit()
        return job.id
    finally:
        db.close()


def _read(job_id: str) -> Job:
    db = SessionLocal()
    try:
        return db.get(Job, job_id)
    finally:
        db.close()


# ── the columns themselves ───────────────────────────────────────────────────────────


def test_the_columns_mask_on_assignment():
    job = Job(type="probe", log=SAID, error=SAID)  # at construction
    assert job.log == MASKED and job.error == MASKED
    job.log = job.log + "\n" + SAID  # and on every later write
    job.error = None
    assert SECRET not in job.log and job.error is None
    agent = Agent(name="a", method="zip_runtime", error=SAID)
    assert agent.error == MASKED
    agent.error = f"uninstall failed: {SAID}"
    assert SECRET not in agent.error


def test_text_without_a_secret_is_stored_as_written():
    line = '{"ts": "2026-12-02T00:00:00.000+00:00", "stage": "package", "msg": "pip ok"}'
    job = Job(type="probe", log=line, error="RuntimeError: no wheel for aarch64")
    assert job.log == line and job.error == "RuntimeError: no wheel for aarch64"


# ── every job kind that writes them ──────────────────────────────────────────────────


def test_the_workspace_bootstrap_job():
    from app.services import workspace_bootstrap as wb

    job_id = _job("workspace_bootstrap")
    db = SessionLocal()
    try:
        wb._append_log(db, job_id, "validate-access", SAID, level="error")
        wb._set_stage(db, job_id, wb.STAGE_ORDER[0], "failed", SAID)
        wb._fail(db, job_id, None, SAID)
    finally:
        db.close()
    job = _read(job_id)
    assert SECRET not in job.log and "[redacted]" in job.log
    assert job.error == MASKED
    assert SECRET not in str(job.payload) and "[redacted]" in str(job.payload)


def test_the_knowledge_base_cleanup_job():
    from app.services import kb_cleanup

    job_id = _job("kb_cleanup")
    kb_cleanup._job_update(job_id, status="failed", message=SAID, level="error", error=SAID)
    job = _read(job_id)
    assert SECRET not in job.log and "[redacted]" in job.log and job.error == MASKED


def test_the_evaluation_pipelines_from_sessions_job():
    from app.evaluation import pipeline_routers as pr

    job_id = _job(pr.FROM_SESSIONS_JOB_TYPE)
    pr._from_sessions_job_update(
        job_id, status="failed", message=SAID, level="error", error=SAID,
        payload_patch={"error": {"code": "from_sessions.failed", "message": SAID,
                                 "detail": None}})
    job = _read(job_id)
    assert SECRET not in job.log and "[redacted]" in job.log and job.error == MASKED
    assert job.payload["error"]["message"] == MASKED


def test_the_delete_job():
    from app.deployer import teardown

    job_id = _job("delete_agent")
    teardown._settle_job_update(job_id, status="failed", message=SAID, level="error",
                                error=SAID)
    job = _read(job_id)
    assert SECRET not in job.log and "[redacted]" in job.log and job.error == MASKED


def test_a_secret_that_json_escapes_is_masked_in_the_log(monkeypatch):
    """A job's log is JSONL: a quote, a backslash or a line break in a secret (a PEM key, a
    proxy password) is stored escaped, and the column sees the escaped text."""
    import json

    from app.deployer import pipeline

    awkward = 'p"ss\\word-with\nquote-0123'
    monkeypatch.setenv("UPSTREAM_API_TOKEN", awkward)
    job = Job(type="probe")
    pipeline._log_line(job, "package", f"tool said {awkward} and stopped", level="error")
    said = json.loads(job.log)["msg"]  # what GET /api/jobs/{id} hands a member
    assert said == "tool said [redacted] and stopped"


def test_the_uninstall_jobs_progress_detail(monkeypatch):
    from app.system_agents import uninstall

    job_id = _job(uninstall.JOB_TYPE)
    db = SessionLocal()
    try:
        monkeypatch.setattr(uninstall, "_fence", lambda _db, jid: (_db.get(Job, jid), None))
        uninstall._progress(db, job_id, "runtime", "failed", SAID)
        db.commit()
    finally:
        db.close()
    payload = _read(job_id).payload
    assert payload["progress"]["runtime"]["detail"] == MASKED


def test_the_evaluation_plan_operations_error_text():
    from app.evaluation.plan import assets

    assert assets._safe_error(RuntimeError(SAID)) == f"RuntimeError: {MASKED}"
    # masked before the cut, so a secret is never left in half at the limit
    padded = RuntimeError("x" * 470 + " " + SECRET)
    assert SECRET[:8] not in assets._safe_error(padded)


# ── failure text inside JSON that code reads back: masked by the writer ──────────────


def test_a_model_probes_errors():
    from app.services import model_probe

    run = model_probe._Run(("exists",))
    run.settle("exists", lambda: (_ for _ in ()).throw(model_probe.ProbeError(SAID)),
               unsettled="no answer")
    assert run.errors["exists"] == MASKED


def test_a_canary_cleanups_step_details(monkeypatch):
    """`runtime_canaries.artifacts.cleanup[]` — the ids in `artifacts` are read back by
    code, so it is not a masked column; the step records are masked where they are stored."""
    from unittest.mock import MagicMock

    from tests.optimization import test_runtime_canaries as canaries

    svc = canaries.canary_svc
    row = canaries._mk_canary(artifacts=canaries._live_artifacts())

    class _OnlineThatFails:
        def delete_for_owner(self, _workspace, _owner_id):
            raise RuntimeError(SAID)

        def disable_for_owner(self, *_args, **_kwargs):
            return None

    monkeypatch.setattr(svc, "_online", lambda: _OnlineThatFails())
    monkeypatch.setattr(svc.canary_infra, "delete_endpoint_quiet", lambda control, **kw: None)
    monkeypatch.setattr(svc.canary_infra, "wait_endpoints_gone", lambda control, **kw: [])
    monkeypatch.setattr(svc, "control_client", MagicMock)

    results = svc.act_cleanup(row.id, lambda _message: None)

    stored = canaries._reload(row.id).artifacts["cleanup"]
    kept = [step for step in stored if step["category"].startswith("online-eval:")]
    assert kept and all(SECRET not in step["detail"] for step in stored)
    assert all("[redacted]" in step["detail"] for step in kept)
    assert results == stored  # what the caller is handed is the masked record too


# ── failure text that is cut, and failure text outside the job tables ──

# a text whose secret straddles the `limit`-th character: cut first, and its beginning stays
def _straddling(limit: int, *, before: str = "x") -> str:
    return before * (limit - 10) + SECRET + " and the rest"


def _no_half_secret(text: str) -> bool:
    return SECRET[:8] not in text


def test_an_online_configurations_failure_reason_is_cut_after_the_mask():
    from types import SimpleNamespace

    from app.evaluation import online

    row = SimpleNamespace(status="ACTIVE", failure_reason=None, updated_at=None)
    online.mark_failed(SimpleNamespace(commit=lambda: None, flush=lambda: None), row,
                       _straddling(1000))
    assert row.status == "FAILED" and _no_half_secret(row.failure_reason)
    assert row.failure_reason.endswith("[redacted]"[: 1000 - 990])


def test_an_evaluation_runs_error_summaries_are_cut_after_the_mask():
    from app.evaluation import service

    limit = service._ERROR_EXCERPT_CHARS
    summary = service.record_errors_summary(
        [{"error_type": "ToolError", "error_message": _straddling(limit)}])
    assert summary is not None and _no_half_secret(summary["first_message"])


def test_a_recommendation_providers_failure_is_cut_after_the_mask():
    from app.optimization.providers.base import OptimizeResult

    assert _no_half_secret(OptimizeResult.failed(_straddling(300)).error)


def test_a_policy_decisions_reason_from_the_gateway_is_cut_after_the_mask():
    import copy

    from app.services import policy_audit
    from tests.policy_principal.conftest import load_fixture

    line = copy.deepcopy(load_fixture("audit_lines.json")["audit_decision_line"])
    line["launchpad.policy.decision"]["reason"] = _straddling(policy_audit.REASON_MAX_CHARS)
    row = policy_audit.row_from_gateway_line(line)
    assert row is not None and row.reason.endswith("…") and _no_half_secret(row.reason)
    assert len(row.reason) == policy_audit.REASON_MAX_CHARS + 1  # the limit, and the mark


def test_a_gateway_reason_that_fits_once_it_is_masked_is_not_marked_as_cut():
    import copy

    from app.services import policy_audit
    from tests.policy_principal.conftest import load_fixture

    line = copy.deepcopy(load_fixture("audit_lines.json")["audit_decision_line"])
    limit = policy_audit.REASON_MAX_CHARS
    line["launchpad.policy.decision"]["reason"] = "x" * (limit - 12) + SECRET  # > limit raw
    row = policy_audit.row_from_gateway_line(line)
    assert row is not None and row.reason == "x" * (limit - 12) + "[redacted]"


@pytest.mark.parametrize("helper, limit",
                         [("_err", "_DETAIL_MAX"), ("short_reason", "_REASON_MAX")])
def test_a_delete_steps_detail_and_reason_are_cut_after_the_mask(helper, limit):
    """Both go into a delete job's steps, its `failed_detail`, `Job.error` and `Job.log`."""
    from app.deployer import teardown

    size = getattr(teardown, limit)
    text = getattr(teardown, helper)(RuntimeError(_straddling(size - len("RuntimeError: "))))
    assert _no_half_secret(text) and len(text) <= size
    assert getattr(teardown, helper)(RuntimeError(SAID)) == f"RuntimeError: {MASKED}"


# a secret of several lines (a PEM key): joined into one line, or cut to its first line,
# it is no longer the value the exact match knows
LINES = "first-line-of-the-key\nsecond-line-0123456789\nthird-line-of-the-key"


@pytest.fixture
def a_secret_of_several_lines(monkeypatch):
    monkeypatch.setenv("SIGNING_PRIVATE_KEY", LINES)


def test_text_is_masked_before_its_lines_are_joined_or_dropped(a_secret_of_several_lines):
    from app.core.errors import redacted_error
    from app.deployer import teardown, zip_runtime
    from app.services.agentcore import runtime

    said = f"cannot parse {LINES} as a key"
    for shown in (
        teardown.short_reason(RuntimeError(said)),
        teardown._err(RuntimeError(said)),
        redacted_error(RuntimeError(said)),
        runtime.bounded_error_text(said),
        zip_runtime._resolver_detail(said),
    ):
        assert "first-line" not in shown and "second-line" not in shown, shown
        assert "cannot parse [redacted] as a key" in shown


def test_a_long_runtime_error_text_still_says_how_much_was_cut():
    from app.services.agentcore import runtime

    limit = runtime.STREAM_ERROR_TEXT_MAX
    assert runtime.bounded_error_text("x" * (limit + 7)) == "x" * limit + "… [+7 chars]"


def test_a_build_directorys_failure_is_cut_after_the_mask():
    from app.deployer import build_dirs

    assert _no_half_secret(build_dirs._short(OSError(_straddling(160 - len("OSError: ")))))


def test_a_runtime_streams_error_text_is_masked_before_it_is_cut():
    from app.services.agentcore import runtime

    limit = runtime.STREAM_ERROR_TEXT_MAX
    assert runtime.bounded_error_text(SAID) == MASKED
    shown = runtime.bounded_error_text(_straddling(limit))
    assert _no_half_secret(shown) and "chars]" in shown


def test_a_conversations_failure_row_is_masked_and_what_was_said_is_not():
    """`chat_messages.text` is content — except on the `error` row, where it is a failure's
    words. Only that row is masked: what a member typed is theirs, to the letter."""
    from app.models.ledger import ChatMessage
    from app.services import chat_ledger

    db = SessionLocal()
    try:
        agent = Agent(name="chat-probe", method="zip_runtime", status="active")
        db.add(agent)
        db.commit()
        agent_id = agent.id
    finally:
        db.close()
    for role in ("user", "error"):
        chat_ledger.save_message(DEFAULT_WORKSPACE_ID, agent_id, "sess-1", role, SAID)
    db = SessionLocal()
    try:
        stored = {m.role: m.text for m in db.query(ChatMessage)
                  .filter(ChatMessage.session_id == "sess-1").all()}
    finally:
        db.close()
    assert stored == {"user": SAID, "error": MASKED}


def test_a_turn_that_fails_tells_the_member_the_masked_failure(monkeypatch, caplog):
    """The `error` event is shown as it happens and kept in the turn's event log — both
    get what `chat_stream` yields. That is the platform's sentence for the
    failure (`turn_errors.turn_failure`), never what the exception said: its words go to
    the backend log, and they are masked there."""
    from app.services import chat, turn_errors

    def boom(*_args, **_kwargs):
        raise RuntimeError(SAID)

    monkeypatch.setattr(chat, "invoke_agent_events", boom)
    agent = Agent(id="a" * 32, name="chat-probe-2", method="zip_runtime", status="active")
    events = list(chat.chat_stream(agent, "hello", session_id="sess-2", actor_id="river"))
    failures = [e for e in events if e["event"] == "error"]
    assert failures and failures[-1]["data"] == {
        "code": "agent.turn_failed", "message": turn_errors.TURN_FAILED_MESSAGE,
        "detail": {"error_type": "RuntimeError"},
    }
    assert SECRET not in repr(events)
    logged = [r.getMessage() for r in caplog.records if r.name == "launchpad.turn"]
    assert any(f"RuntimeError: {MASKED}" in line for line in logged)
    assert SECRET not in "".join(logged)


def test_a_refused_turn_tells_the_member_the_masked_refusal(monkeypatch):
    """A refusal is an `AppError`: its envelope — message and detail — is the `error`
    event, and a policy's or an upstream's words in it are text this backend did not
    write."""
    from app.core.errors import AppError
    from app.services import chat

    def refuse(*_args, **_kwargs):
        raise AppError("policy.denied", SAID, {"reason": SAID, "matched": [SAID]}, 403)

    monkeypatch.setattr(chat, "invoke_agent_events", refuse)
    agent = Agent(id="b" * 32, name="chat-probe-3", method="zip_runtime", status="active")
    events = list(chat.chat_stream(agent, "hello", session_id="sess-3", actor_id="river"))
    failure = events[-1]
    assert failure["event"] == "error" and SECRET not in repr(failure)
    assert failure["data"]["code"] == "policy.denied"
    assert failure["data"]["message"] == MASKED
    assert failure["data"]["detail"] == {"reason": MASKED, "matched": [MASKED]}


def test_a_refusal_answered_as_a_response_is_masked_like_the_event():
    """The same envelope, on the entrances that answer instead of streaming — and on
    every other route: an `AppError`'s message and detail leave through one handler."""
    import asyncio
    import json

    from app.core.errors import AppError, app_error_handler

    refusal = AppError("gateway.unauthorized", SAID, {"body": SAID, "status": 401}, 401)
    answer = asyncio.run(app_error_handler(None, refusal))
    assert answer.status_code == 401
    assert json.loads(answer.body) == {
        "code": "gateway.unauthorized", "message": MASKED,
        "detail": {"body": MASKED, "status": 401},
    }


def test_a_turn_refused_at_the_session_gate_is_one_masked_error_event(monkeypatch):
    from app.core.errors import AppError
    from app.services import chat

    def not_yours(*_args, **_kwargs):
        raise AppError("chat.session_not_found", SAID, {"said": SAID}, 404)

    monkeypatch.setattr(chat, "own_session", not_yours)
    agent = Agent(id="c" * 32, name="chat-probe-4", method="zip_runtime", status="active")
    events = list(chat.chat_stream(agent, "hello", session_id="sess-4", actor_id="river"))
    assert events == [{"event": "error", "data": {
        "code": "chat.session_not_found", "message": MASKED, "detail": {"said": MASKED}}}]


def test_a_runtime_stream_that_ends_on_an_error_frame_is_a_masked_error_event(monkeypatch,
                                                                              caplog):
    """The runtime's last frame is told as `agent.runtime_error` with its class:
    neither the frame's text nor its detail reaches the member, and the log
    line that keeps the text is masked."""
    from app.services import chat, turn_errors
    from app.services.agentcore.runtime import SdkStreamError

    def ends_badly(*_args, **_kwargs):
        raise SdkStreamError(SAID, error_type="ToolError", detail={"said": SAID})
        yield  # a generator, like the real one

    monkeypatch.setattr(chat, "invoke_agent_events", ends_badly)
    agent = Agent(id="d" * 32, name="chat-probe-5", method="zip_runtime", status="active")
    failure = list(chat.chat_stream(agent, "hello", session_id="sess-5", actor_id="river"))[-1]
    assert failure["event"] == "error" and SECRET not in repr(failure)
    assert failure["data"]["code"] == "agent.runtime_error"
    assert failure["data"]["message"].startswith(turn_errors.RUNTIME_ERROR_MESSAGE)
    assert failure["data"]["detail"]["error_type"] == "ToolError"
    assert "said" not in failure["data"]["detail"] and MASKED not in repr(failure)
    logged = [r.getMessage() for r in caplog.records if r.name == "launchpad.turn"]
    assert any(f"SdkStreamError: {MASKED}" in line for line in logged)
    assert SECRET not in "".join(logged)


def test_a_policy_refusal_from_the_runtime_is_masked_and_an_answer_is_not(monkeypatch):
    """`policy_denied` carries the refusal's reason (the same words are a masked column in
    `policy_decisions`); a `delta` is the conversation and is never rewritten."""
    from app.services import chat

    def refused_by_policy(*_args, **_kwargs):
        yield {"event": "delta", "data": {"text": SAID}}
        yield {"event": "policy_denied", "data": {"tool": "search", "reason": SAID}}

    monkeypatch.setattr(chat, "invoke_agent_events", refused_by_policy)
    agent = Agent(id="e" * 32, name="chat-probe-6", method="zip_runtime", status="active")
    events = {e["event"]: e["data"] for e in chat.chat_stream(
        agent, "hi", session_id="sess-6", actor_id="river")}
    assert events["policy_denied"] == {"tool": "search", "reason": MASKED}
    assert events["delta"] == {"text": SAID}


def test_every_error_event_of_a_turn_is_built_in_one_place():
    """`chat._failure` is where an `error` event is masked: no other line of the module
    builds one."""
    import inspect

    from app.services import chat

    lines = [line for line in inspect.getsource(chat).splitlines() if '"event": "error"' in line]
    assert lines == ['    return {"event": "error", "data": masked(data)}']


@pytest.mark.parametrize("mode", ["auto", "evaluate", "fetch", False])
def test_a_bulk_update_leaves_no_raw_text_on_a_loaded_object(mode):
    """A bulk `update()` copies its raw values onto the objects the session has loaded,
    past the attribute hook. The row is stored masked; the loaded object — which a
    handler may answer with before any reload — is masked right after the statement."""
    from sqlalchemy import update

    db = SessionLocal()
    try:
        job = Job(type="probe", status="running", error="earlier")
        db.add(job)
        db.commit()
        db.execute(update(Job).where(Job.id == job.id).values(error=SAID, status="failed")
                   .execution_options(synchronize_session=mode))
        assert SECRET not in (job.error or "")
        if mode is not False:  # the object follows the statement, masked
            assert (job.error, job.status) == (MASKED, "failed")
        assert job not in db.dirty  # and that did not make it look modified
        db.commit()
        db.refresh(job)
        assert job.error == MASKED
    finally:
        db.close()


def _two_jobs():
    db = SessionLocal()
    first = Job(type="probe", status="running", error="first")
    second = Job(type="probe", status="running", error="second")
    db.add_all([first, second])
    db.commit()
    return db, first, second


def _stored_job(job_id):
    db = SessionLocal()
    try:
        row = db.get(Job, job_id)
        return row.error, row.log, row.status
    finally:
        db.close()


@pytest.mark.parametrize("values", [{"status": "failed"}, {"status": "failed", "error": SAID}])
def test_a_bulk_update_keeps_what_another_loaded_row_has_not_flushed_yet(values):
    """The session does not autoflush: an assignment made before a bulk update is still
    pending when it runs, on a row the statement does not touch. It is stored at the
    commit, whether or not the statement carried a secret."""
    from sqlalchemy import update

    db, first, second = _two_jobs()
    try:
        second.error = "words not flushed yet"
        second.log = "a line not flushed yet\n"
        db.execute(update(Job).where(Job.id == first.id).values(**values))
        db.commit()
    finally:
        db.close()
    assert _stored_job(second.id)[:2] == ("words not flushed yet", "a line not flushed yet\n")
    assert _stored_job(first.id)[0] == (MASKED if "error" in values else "first")


def test_a_bulk_update_keeps_a_pending_write_to_another_column_of_its_row():
    from sqlalchemy import update

    db, first, _second = _two_jobs()
    try:
        first.log = "a line not flushed yet\n"
        db.execute(update(Job).where(Job.id == first.id).values(error=SAID))
        assert first.error == MASKED
        db.commit()
    finally:
        db.close()
    assert _stored_job(first.id)[:2] == (MASKED, "a line not flushed yet\n")


def test_a_bulk_update_that_matches_nothing_changes_nothing_loaded():
    from sqlalchemy import update

    db, first, second = _two_jobs()
    try:
        first.error = "words not flushed yet"
        db.execute(update(Job).where(Job.id == "no-such-job").values(error=SAID))
        assert (first.error, second.error) == ("words not flushed yet", "second")
        db.commit()
    finally:
        db.close()
    assert _stored_job(first.id)[0] == "words not flushed yet"
    assert _stored_job(second.id)[0] == "second"


@pytest.mark.parametrize("shape", ["attribute key", "ordered", "json column"])
def test_every_way_of_writing_a_bulk_update_leaves_the_loaded_object_masked(shape):
    from sqlalchemy import update

    from app.models.ledger import KnowledgeBase

    db = SessionLocal()
    try:
        if shape == "json column":
            row = KnowledgeBase(kb_id="k" * 32, workspace_id=DEFAULT_WORKSPACE_ID,
                                name="kb-probe", failure_reasons=[])
            db.add(row)
            db.commit()
            db.execute(update(KnowledgeBase).where(KnowledgeBase.kb_id == row.kb_id)
                       .values(failure_reasons=[{"reason": SAID}]))
            assert row.failure_reasons == [{"reason": MASKED}]
            return
        job = Job(type="probe", status="running", error="earlier")
        db.add(job)
        db.commit()
        statement = update(Job).where(Job.id == job.id)
        statement = (statement.values({Job.error: SAID}) if shape == "attribute key"
                     else statement.ordered_values((Job.status, "failed"), (Job.error, SAID)))
        db.execute(statement)
        assert job.error == MASKED
    finally:
        db.close()


def test_a_bulk_update_runs_its_statement_once_and_answers_with_its_result():
    from sqlalchemy import event, update

    from app.core.db import engine

    db, first, _second = _two_jobs()
    ran: list[str] = []

    def count(_conn, _cursor, statement, *_rest):
        if statement.lstrip().upper().startswith("UPDATE"):
            ran.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        assert db.execute(update(Job).where(Job.id == first.id).values(error=SAID)).rowcount == 1
        plain = update(Job).where(Job.id == first.id).values(status="failed")
        assert db.execute(plain).rowcount == 1
    finally:
        event.remove(engine, "before_cursor_execute", count)
        db.close()
    assert len(ran) == 2
