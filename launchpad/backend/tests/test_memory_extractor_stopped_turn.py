"""The extraction function and a turn its sender stopped.

"Stop generating" ends a turn on the page; the agent's environment runs about ten seconds
more, and an answer finished in that time is recorded as usual — its event reaches this
function although nobody saw the answer's end. The console keeps a mark beside the
session's events while it ends the environment and then removes what was written after
the stop (``app/services/stopped_record.py``). Pins, on the function's side:

* an event written from the mark's ``cut`` on is not extracted while the mark holds — and
  its message is redelivered, never dropped;
* redelivered after the console took the event back, the message is acknowledged and the
  job reads as skipped, not as a failure;
* an event that was kept is extracted on redelivery like any other;
* an earlier, ordinary turn still in the queue is extracted at once, mark or no mark;
* a mark that ran out (a console that died mid-way) or cannot be read changes nothing.
"""

import importlib.util
import json
import logging
import sys
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError

from app.services import opensearch_http as core
from app.services import stopped_record
from app.services.stopped_record import AgentRecord, StoppedTurn
from tests.memory_fakes import FakeS3, sent_by_agent
from tests.test_memory_extractor import (
    ACTOR,
    BUCKET,
    LAMBDA_DIR,
    NO_ROLL,
    STORE,
    T0,
    _deps,
    _event,
    _msg,
)


@pytest.fixture(scope="module")
def handler():
    # loaded the way Lambda loads it: `import opensearch_http` resolves beside the file
    sys.path.insert(0, str(LAMBDA_DIR))
    spec = importlib.util.spec_from_file_location(
        "memory_extractor_handler_stopped_turn", LAMBDA_DIR / "handler.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    sys.path.remove(str(LAMBDA_DIR))


PREFIX = f"memory/{STORE}/{ACTOR}/session_sess-1/"
OUTPUTS = ['["User likes green tea"]', "[]", "Chatted about tea."]
STOPPED_AT = T0 + timedelta(seconds=30)
TURN = StoppedTurn("sess-1", T0 + timedelta(seconds=20), STOPPED_AT)


def _mark(deps, *, until=None, cut=None) -> None:
    body = {"cut": (cut or TURN.cut).isoformat(),
            "until": (until or STOPPED_AT + timedelta(seconds=900)).isoformat()}
    deps.s3.put_object(Bucket=BUCKET, Key=PREFIX + stopped_record.MARK,
                       Body=json.dumps(body).encode())


def _job(deps):
    (job,) = deps.opensearch.indices[core.jobs_index("t1")].values()
    return job


def _records(deps) -> list:
    return list(deps.opensearch.indices[core.memory_index("t1")].values())


def test_the_function_reads_the_mark_the_console_writes(handler):
    """One name and one shape on both sides: the console's own writer is what marks."""
    deps = _deps(handler, OUTPUTS)
    AgentRecord(deps.s3, BUCKET, [PREFIX], clock=lambda: STOPPED_AT).announce(TURN)
    assert handler.STOP_MARK == stopped_record.MARK
    late, _ = _event(deps, "write an article", "the whole article", ts=STOPPED_AT)
    assert handler._stop_in_flight(deps, BUCKET, late)
    early, _ = _event(deps, "hello", "hi", ts=T0)
    assert handler._stop_in_flight(deps, BUCKET, early) is None


def test_an_event_written_after_the_stop_is_not_extracted_and_not_dropped(handler):
    deps = _deps(handler, OUTPUTS)
    _mark(deps)
    key, _ = _event(deps, "write an article", "the whole article, finished after the stop",
                    ts=STOPPED_AT + timedelta(seconds=8))

    with pytest.raises(handler.RetryableError) as refused:
        handler.process_message(_msg(key), deps)

    assert isinstance(refused.value, handler.TurnStopped)
    assert not isinstance(refused.value, handler.DroppedMessage)
    assert deps.chat.converse_calls == [] and _records(deps) == []
    job = _job(deps)
    assert (job["status"], job["skip_code"]) == ("SKIPPED", "turn_stopped")


def test_redelivered_after_the_event_was_taken_back_the_job_is_skipped_not_failed(handler):
    deps = _deps(handler, OUTPUTS)
    _mark(deps)
    key, _ = _event(deps, "write an article", "finished after the stop",
                    ts=STOPPED_AT + timedelta(seconds=8))
    with pytest.raises(handler.TurnStopped):
        handler.process_message(_msg(key), deps)
    # the console settles the stop: the event and the mark are gone
    del deps.s3.objects[(BUCKET, key)]
    del deps.s3.objects[(BUCKET, PREFIX + stopped_record.MARK)]

    with pytest.raises(handler.DroppedMessage):
        handler.process_message(_msg(key), deps)

    job = _job(deps)
    assert (job["status"], job["skip_code"]) == ("SKIPPED", "turn_stopped")
    assert "stopped by its sender" in job["skip_reason"]
    assert "failure_reason" not in job
    assert deps.chat.converse_calls == [] and _records(deps) == []


def test_an_event_that_was_kept_is_extracted_on_redelivery(handler):
    """Within the cut's margin but written before the stop: the console keeps it, and the
    message that waited for the stop to be settled is extracted like any other."""
    deps = _deps(handler, OUTPUTS)
    _mark(deps)
    key, _ = _event(deps, "I like green tea", "Noted!", ts=TURN.cut)
    with pytest.raises(handler.TurnStopped):
        handler.process_message(_msg(key, merge=NO_ROLL), deps)
    del deps.s3.objects[(BUCKET, PREFIX + stopped_record.MARK)]

    out = handler.process_message(_msg(key, merge=NO_ROLL), deps)

    assert out["status"] == "COMPLETED" and out["counts"]["facts"] == 1
    job = _job(deps)
    assert job["status"] == "COMPLETED"
    assert job["skip_code"] is None and job["skip_reason"] is None


def test_an_earlier_turn_still_in_the_queue_is_extracted_while_the_mark_holds(handler):
    deps = _deps(handler, OUTPUTS)
    _mark(deps)
    key, _ = _event(deps, "I like green tea", "Noted!", ts=TURN.cut - timedelta(seconds=1))

    out = handler.process_message(_msg(key, merge=NO_ROLL), deps)

    assert out["status"] == "COMPLETED" and out["counts"]["facts"] == 1
    assert "skip_code" not in _job(deps)


def test_a_mark_that_ran_out_does_not_keep_a_conversation_from_being_extracted(handler):
    deps = _deps(handler, OUTPUTS)
    _mark(deps, until=T0)          # the function's clock reads T0: the mark is over
    key, _ = _event(deps, "I like green tea", "Noted!", ts=STOPPED_AT + timedelta(seconds=8))
    out = handler.process_message(_msg(key, merge=NO_ROLL), deps)
    assert out["status"] == "COMPLETED"


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"cut": "soon", "until": "later"}',
                                  b'{"cut": 5, "until": null}', b"[]"])
def test_a_mark_that_cannot_be_read_changes_nothing(handler, body):
    deps = _deps(handler, OUTPUTS)
    deps.s3.put_object(Bucket=BUCKET, Key=PREFIX + stopped_record.MARK, Body=body)
    key, _ = _event(deps, "I like green tea", "Noted!", ts=STOPPED_AT + timedelta(seconds=8))
    out = handler.process_message(_msg(key, merge=NO_ROLL), deps)
    assert out["status"] == "COMPLETED"


def _refusing(code: str):
    class Refusing(FakeS3):
        def get_object(self, *, Bucket, Key, **kw):
            if Key.endswith(stopped_record.MARK):
                raise ClientError({"Error": {"Code": code, "Message": "no"}}, "GetObject")
            return super().get_object(Bucket=Bucket, Key=Key, **kw)

    return Refusing()


def test_a_mark_the_function_may_not_read_does_not_stop_extraction(handler):
    """A role without the right to list the bucket is answered 403 for a key that is not
    there: every event would otherwise wait for ever."""
    deps = _deps(handler, OUTPUTS)
    refusing = _refusing("AccessDenied")
    refusing.objects = deps.s3.objects
    deps.s3 = refusing
    key, _ = _event(deps, "I like green tea", "Noted!")
    assert handler.process_message(_msg(key, merge=NO_ROLL), deps)["status"] == "COMPLETED"


def test_a_mark_s3_could_not_answer_for_has_the_message_redelivered(handler):
    deps = _deps(handler, OUTPUTS)
    refusing = _refusing("SlowDown")
    refusing.objects = deps.s3.objects
    deps.s3 = refusing
    key, _ = _event(deps, "I like green tea", "Noted!")
    with pytest.raises(handler.RetryableError):
        handler.process_message(_msg(key, merge=NO_ROLL), deps)
    assert deps.chat.converse_calls == []


def test_no_mark_no_change_and_a_short_term_only_message_never_asks(handler):
    deps = _deps(handler, OUTPUTS)
    key, _ = _event(deps, "I like green tea", "Noted!")
    assert handler.process_message(_msg(key, merge=NO_ROLL), deps)["status"] == "COMPLETED"
    assert "skip_code" not in _job(deps)
    deps = _deps(handler, [])
    _mark(deps)
    key, _ = _event(deps, "a", "b", ts=STOPPED_AT + timedelta(seconds=8))
    assert handler.process_message(_msg(key, long_term=False), deps)["status"] == "SKIPPED"


def test_the_batch_handler_has_the_waiting_message_redelivered(handler, monkeypatch, caplog):
    deps = _deps(handler, OUTPUTS)
    _mark(deps)
    key, _ = _event(deps, "write an article", "finished after the stop",
                    ts=STOPPED_AT + timedelta(seconds=8))
    monkeypatch.setattr(handler, "default_deps", lambda: deps)
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    event = sent_by_agent(monkeypatch, deps.s3, BUCKET, ACTOR.split("__")[0], {
        "Records": [{"messageId": "m1", "body": json.dumps(_msg(key))}]})

    assert handler.lambda_handler(event, None) == {
        "batchItemFailures": [{"itemIdentifier": "m1"}]}

    (line,) = [r.getMessage() for r in caplog.records if r.getMessage().startswith("message=m1")]
    assert "outcome=retry" in line and "stopped by its sender" in line
