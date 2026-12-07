"""What the agent remembers of a stopped answer is what the page shows, not more.

Closing the response does not stop an agent, and
ending its environment takes about ten seconds: an answer with less than that left is
finished there and recorded as usual (session record, short-term event, the message that
starts long-term extraction). The page shows the answer cut off, and the agent — asked
"did you finish?" — would say yes and quote an ending nobody has seen. An answer stopped
earlier is never finished, so only a late stop leaves such a record.

The hub takes the conversation's memory prefix back to the moment of the stop once the
environment is ended, before the conversation's next turn reaches the runtime
(``services/stopped_record``). Pins:

* the stand-in for S3 keeps object versions like a bucket with versioning on;
* through the Chat route: a turn stopped late leaves, on the agent's side, the question and
  nothing written after the stop — the next turn's runtime call finds the record like that;
* what is taken back is that conversation's, from the stop on: an earlier turn of the same
  conversation, another conversation, another person and another agent keep every version;
* a file the agent overwrites has its earlier content again; without the right to read
  versions only what is written once is removed and the rest is counted, not deleted;
* nothing here can keep a conversation from going on.

Hermetic: temp ledger, ``invoke_agent_events`` and the environment's end stubbed.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

import app.routers.chat as chat_router
import app.services.chat as chat_service
from app.services import chat_turns, memory_backend, principal_mint, stopped_record
from app.services import opensearch_http as core
from app.services.stopped_record import MARK, AgentRecord, StoppedTurn
from app.services.workspace import WorkspaceContext
from tests.conftest import set_default_resources
from tests.test_chat_api import make_active_agent
from tests.test_chat_async_turns import SID, _frames

BUCKET = "launchpad-artifacts-t1"
STORE = "launchpad_memory-default"
STOP = "/api/chat/{agent}/sessions/{sid}/turns/{turn}/stop"
T0 = datetime(2026, 12, 4, 9, 0, 0, tzinfo=UTC)
RESOURCES = {"memory_os_endpoint": "search-mem.example", "memory_id": STORE,
             "artifacts_bucket": BUCKET}


class VersionedS3:
    """A bucket with versioning on: every write is a new version, a plain delete leaves a
    delete marker, a delete that names a version removes that version. Times are told to
    the second, as S3's listings tell them. ``versions=False`` refuses the version listing
    the way a role without ``s3:ListBucketVersions`` is refused."""

    def __init__(self, clock=lambda: datetime.now(UTC), *, versions: bool = True,
                 page: int = 1000) -> None:
        self.clock = clock
        self.versions = versions
        self.page = page
        self.log: list[dict[str, Any]] = []   # every version ever written, oldest first
        self.refuses = ""                      # a delete of a key that has this is refused
        self.calls: list[tuple[str, str]] = []

    # -- writes ----------------------------------------------------------------------

    def _write(self, key: str, body: bytes | None) -> None:
        self.log.append({"Key": key, "VersionId": uuid.uuid4().hex, "Body": body,
                         "LastModified": self.clock().replace(microsecond=0)})

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, **kw: Any) -> dict:
        assert Bucket == BUCKET
        self.calls.append(("put", Key))
        self._write(Key, bytes(Body))
        return {}

    def delete_objects(self, *, Bucket: str, Delete: dict, **kw: Any) -> dict:
        assert Bucket == BUCKET
        errors = []
        for obj in Delete["Objects"]:
            self.calls.append(("delete", obj["Key"]))
            if self.refuses and self.refuses in obj["Key"]:
                errors.append({"Key": obj["Key"], "Code": "AccessDenied"})
            elif "VersionId" in obj:
                self.log = [v for v in self.log if v["VersionId"] != obj["VersionId"]]
            elif self._current(obj["Key"]) is not None:
                self._write(obj["Key"], None)  # a delete marker
        return {"Errors": errors} if errors else {}

    # -- reads -----------------------------------------------------------------------

    def _current(self, key: str) -> dict[str, Any] | None:
        mine = [v for v in self.log if v["Key"] == key]
        return mine[-1] if mine and mine[-1]["Body"] is not None else None

    def get_object(self, *, Bucket: str, Key: str, **kw: Any) -> dict:
        entry = self._current(Key)
        if entry is None:
            raise ClientError({"Error": {"Code": "NoSuchKey", "Message": "gone"}}, "GetObject")
        body = entry["Body"]
        return {"Body": SimpleNamespace(read=lambda: body)}

    def list_objects_v2(self, *, Bucket: str, Prefix: str = "",
                        ContinuationToken: str | None = None, **kw: Any) -> dict:
        self.calls.append(("list", Prefix))
        keys = sorted({v["Key"] for v in self.log
                       if v["Key"].startswith(Prefix) and self._current(v["Key"])})
        start = int(ContinuationToken or 0)
        more = start + self.page < len(keys)
        return {"Contents": [{"Key": k, "LastModified": self._current(k)["LastModified"]}
                             for k in keys[start:start + self.page]],
                "IsTruncated": more,
                **({"NextContinuationToken": str(start + self.page)} if more else {})}

    def list_object_versions(self, *, Bucket: str, Prefix: str = "",
                             KeyMarker: str | None = None,
                             VersionIdMarker: str | None = None, **kw: Any) -> dict:
        self.calls.append(("list-versions", Prefix))
        if not self.versions:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}},
                              "ListObjectVersions")
        rows = sorted((v for v in self.log if v["Key"].startswith(Prefix)),
                      key=lambda v: (v["Key"], -self.log.index(v)))
        start = 0
        if KeyMarker:
            start = 1 + next(i for i, v in enumerate(rows)
                             if (v["Key"], v["VersionId"]) == (KeyMarker, VersionIdMarker))
        chunk = rows[start:start + self.page]
        more = start + self.page < len(rows)
        out: dict[str, Any] = {
            "Versions": [{k: v[k] for k in ("Key", "VersionId", "LastModified")}
                         for v in chunk if v["Body"] is not None],
            "DeleteMarkers": [{k: v[k] for k in ("Key", "VersionId", "LastModified")}
                              for v in chunk if v["Body"] is None],
            "IsTruncated": more,
        }
        if more:
            out |= {"NextKeyMarker": chunk[-1]["Key"],
                    "NextVersionIdMarker": chunk[-1]["VersionId"]}
        return out

    # -- what a test looks at ----------------------------------------------------------

    def text(self, key: str) -> str | None:
        entry = self._current(key)
        return entry["Body"].decode() if entry else None

    def keys(self, prefix: str = "") -> list[str]:
        return sorted({v["Key"] for v in self.log
                       if v["Key"].startswith(prefix) and self._current(v["Key"])})

    def snapshot(self, prefix: str) -> list[tuple[str, str]]:
        """Every version under ``prefix``, delete markers included."""
        return [(v["Key"], v["VersionId"]) for v in self.log if v["Key"].startswith(prefix)]


class Clock:
    def __init__(self, at: datetime = T0) -> None:
        self.at = at

    def __call__(self) -> datetime:
        return self.at

    def tick(self, seconds: float) -> datetime:
        self.at += timedelta(seconds=seconds)
        return self.at


def _prefix(actor: str, session: str, store: str = STORE) -> str:
    return f"memory/{store}/{actor}/session_{session}/"


def _message(n: int) -> str:
    return f"agents/agent_default/messages/message_{n}.json"


STATE = "agents/agent_default/agent.json"   # rewritten after every message
MIRROR = "dsh/session.log"                  # a session log mirrored whole after a turn


# ---------------------------------------------------------------------------
# through the Chat route
# ---------------------------------------------------------------------------

HEAD = [
    {"event": "delta", "data": {"text": "Part one. The basin lies on the upper Yangtze. "}},
    {"event": "delta", "data": {"text": "Part two. Its rivers "}},
]
SEEN = "Part one. The basin lies on the upper Yangtze. Part two. Its rivers "
UNSEEN = "gather at Chongqing. Part three. The last part, which nobody was shown."


class AgentSide:
    """What a platform-template agent does with its memory, as measured: the question is
    recorded when the turn starts, the answer when it is FINISHED — and a closed response
    does not keep it from finishing while its environment is being ended."""

    HOLD = object()

    def __init__(self, s3: VersionedS3, clock: Clock) -> None:
        self.s3, self.clock = s3, clock
        self.scripts: list[list] = []
        self.sent: list[str] = []
        self.remembered: list[list[tuple[str, str]]] = []  # the record at each turn's start
        self.unfinished: dict[str, str] | None = None
        self.queue: list[dict[str, Any]] = []
        self.prefix = ""
        self.trace: list[str] = []
        self.ending_takes = 0.0
        self.end_fails = False
        self.finishes_while_ending = True
        self.writes_here = True                 # False: its record is somewhere else

    def _append(self, role: str, text: str) -> None:
        if not self.writes_here:
            return
        n = len(self.s3.keys(self.prefix + "agents/agent_default/messages/"))
        self.s3.put_object(Bucket=BUCKET, Key=self.prefix + _message(n),
                           Body=json.dumps({"role": role, "text": text}).encode())
        self.s3.put_object(Bucket=BUCKET, Key=self.prefix + STATE,
                           Body=json.dumps({"messages": n + 1}).encode())

    def record(self) -> list[tuple[str, str]]:
        out = []
        for key in self.s3.keys(self.prefix + "agents/agent_default/messages/"):
            body = json.loads(self.s3.text(key))
            out.append((body["role"], body["text"]))
        return out

    def _finish(self, question: str, answer: str) -> None:
        if not self.writes_here:
            return
        self._append("assistant", answer)
        ts = self.clock()
        event = core.turn_event("actor", "session", question, answer, ts)
        key = self.prefix + "events/" + core.event_key(ts, event["eventId"][:8])
        self.s3.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(event).encode())
        self.s3.put_object(Bucket=BUCKET, Key=self.prefix + MIRROR,
                           Body=json.dumps(self.record()).encode())
        self.queue.append({"kind": "memory_extract", "event_key": key})

    def runtime(self, agent, prompt, **kwargs):
        """``invoke_agent_events``: one turn on the agent's side."""
        self.trace.append("runtime")
        self.prefix = _prefix(kwargs["actor_id"], kwargs["session_id"])
        self.sent.append(prompt)
        self.remembered.append(self.record())
        self._append("user", prompt)
        script = self.scripts.pop(0) if self.scripts else [
            {"event": "delta", "data": {"text": "ok"}}]
        answer = ""
        for event in script:
            if event is self.HOLD:
                # the model goes on writing; the hub is told nothing more
                self.unfinished = {"question": prompt, "answer": answer + UNSEEN}
                for _ in range(600):
                    time.sleep(0.02)
                    yield {"event": "heartbeat", "data": {}}
                raise AssertionError("nobody stopped the turn")
            answer += event["data"].get("text", "")
            yield event
        self._finish(prompt, answer)

    def end_environment(self, agent, session_id, workspace=None):
        """``stop_agent_session``: eight seconds pass, in which the answer is finished."""
        self.trace.append("ending")
        self.clock.tick(8)
        if self.unfinished and self.finishes_while_ending:
            self._finish(**self.unfinished)
        self.unfinished = None
        time.sleep(self.ending_takes)
        self.clock.tick(3)
        self.trace.append("ended")
        if self.end_fails:
            raise RuntimeError("the environment could not be ended")
        return {"ended": True, "already_ended": False}


@pytest.fixture
def side(monkeypatch):
    clock = Clock(datetime.now(UTC))
    s3 = VersionedS3(clock)
    agent_side = AgentSide(s3, clock)
    monkeypatch.setattr(chat_service, "invoke_agent_events", agent_side.runtime)
    monkeypatch.setattr(chat_router, "stop_agent_session", agent_side.end_environment)

    def for_turn(agent, workspace, memory_actor, session_id):
        agent_side.trace.append("record-built")
        return AgentRecord(s3, BUCKET, [_prefix(memory_actor, session_id)], clock)

    monkeypatch.setattr(stopped_record, "for_turn", for_turn)
    return agent_side


def _send(client, agent_id: str, prompt: str, sid: str = SID):
    res = client.post(f"/api/chat/{agent_id}", json={"prompt": prompt, "session_id": sid})
    assert res.status_code == 200, res.text
    return _frames(res.text)


def _send_and_stop(client, side: AgentSide, agent_id: str, prompt: str, turn: int) -> None:
    side.scripts.append([*HEAD, AgentSide.HOLD])
    out: dict = {}
    sender = threading.Thread(target=lambda: out.update(
        frames=_send(client, agent_id, prompt)), daemon=True)
    sender.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        live = chat_turns.live_run(agent_id, SID)
        if live is not None and live.turn == turn and live.seq >= 1 + len(HEAD):
            break
        time.sleep(0.01)
    else:
        raise AssertionError("the turn did not start")
    res = client.post(STOP.format(agent=agent_id, sid=SID, turn=turn))
    assert res.status_code == 200 and res.json()["stopping"] is True, res.text
    sender.join(timeout=10)
    assert not sender.is_alive()
    assert out["frames"][-1][:2] == ("done", {"stopped": True})


def _settled(agent_id: str) -> None:
    deadline = time.monotonic() + 10
    while chat_turns._ENDINGS.in_flight(chat_turns.turn_key(agent_id, SID)):
        assert time.monotonic() < deadline, "the ending never finished"
        time.sleep(0.01)


def test_an_answer_finished_after_the_stop_is_not_what_the_agent_remembers(client, side):
    agent_id = make_active_agent(method="container", name="late-stop")
    _send(client, agent_id, "hello")                       # an ordinary turn, kept whole
    before = side.s3.snapshot(side.prefix)
    _send_and_stop(client, side, agent_id, "Write an article in three parts.", turn=2)

    _send(client, agent_id, "Did you finish your last answer?")

    # what the agent's own record held when the next turn reached it: the earlier turn,
    # the stopped question, and NOT the answer it finished while it was being ended
    assert side.remembered[-1] == [
        ("user", "hello"), ("assistant", "ok"),
        ("user", "Write an article in three parts."),
    ]
    remembered = json.dumps(side.remembered[-1])
    assert "nobody was shown" not in remembered
    # nothing under the conversation's prefix holds the unseen text any more — not the
    # short-term event, not the mirrored log, not a left-over version of either
    for version in side.s3.log:
        assert b"nobody was shown" not in (version["Body"] or b""), version["Key"]
    # the late event is gone, so the message that asked for its extraction finds nothing
    late = side.queue[1]["event_key"]
    assert side.s3.text(late) is None
    # … and the note tells the agent exactly what the page kept
    sent = side.sent[-1]
    assert SEEN.strip() in sent and "nobody was shown" not in sent
    assert sent.endswith("Did you finish your last answer?")
    # the earlier turn: every version it wrote is still there
    assert set(before) <= set(side.s3.snapshot(side.prefix))
    # the mark is gone with the ending
    assert side.s3.text(side.prefix + MARK) is None
    _settled(agent_id)


def test_the_files_the_agent_overwrites_read_as_they_did_at_the_stop(client, side):
    agent_id = make_active_agent(method="container", name="late-stop-files")
    _send(client, agent_id, "hello")
    mirrored = side.s3.text(side.prefix + MIRROR)
    _send_and_stop(client, side, agent_id, "Write an article in three parts.", turn=2)
    _settled(agent_id)
    # the mirrored log was overwritten with the finished answer during the ending: it
    # reads as after the earlier turn again; the state file as when the question arrived
    assert side.s3.text(side.prefix + MIRROR) == mirrored
    assert json.loads(side.s3.text(side.prefix + STATE)) == {"messages": 3}


def test_the_record_is_taken_back_before_the_next_turn_reaches_the_runtime(client, side):
    """No window: the next message is sent the moment the page allows it, while the
    environment is still being ended — its runtime call comes after the taking back."""
    agent_id = make_active_agent(method="container", name="late-stop-order")
    side.ending_takes = 0.4
    _send_and_stop(client, side, agent_id, "Write an article in three parts.", turn=1)
    assert chat_turns._ENDINGS.in_flight(chat_turns.turn_key(agent_id, SID))

    _send(client, agent_id, "go on")

    assert side.trace == ["runtime", "record-built", "ending", "ended", "runtime"]
    assert side.remembered[-1] == [("user", "Write an article in three parts.")]
    _settled(agent_id)


def test_a_stop_early_in_the_answer_and_a_conversation_nobody_stopped_lose_nothing(
        client, side):
    agent_id = make_active_agent(method="container", name="early-stop")
    _send(client, agent_id, "first")
    _send(client, agent_id, "second")
    assert side.sent == ["first", "second"]
    assert not any(kind == "list-versions" for kind, _ in side.s3.calls)
    whole = side.s3.snapshot(side.prefix)

    # stopped with far more than the ending's seconds left: nothing is finished there
    side.finishes_while_ending = False
    _send_and_stop(client, side, agent_id, "Write a very long story.", turn=3)
    _settled(agent_id)
    assert side.record() == [
        ("user", "first"), ("assistant", "ok"), ("user", "second"), ("assistant", "ok"),
        ("user", "Write a very long story."),
    ]
    assert set(whole) <= set(side.s3.snapshot(side.prefix))


def test_a_record_that_cannot_be_taken_back_does_not_hold_the_conversation(
        client, side, monkeypatch, caplog):
    agent_id = make_active_agent(method="container", name="late-stop-refused")

    def refused(**kw):
        raise ClientError({"Error": {"Code": "SlowDown", "Message": "busy"}},
                          "ListObjectVersions")

    monkeypatch.setattr(side.s3, "list_object_versions", refused)
    caplog.set_level(logging.WARNING, logger="app.services.stopped_record")
    _send_and_stop(client, side, agent_id, "Write an article in three parts.", turn=1)

    frames = _send(client, agent_id, "Did you finish?")

    assert frames[-1][0] == "done"
    assert SEEN.strip() in side.sent[-1]            # the note is carried all the same
    assert any("was not taken back" in r.getMessage() for r in caplog.records)
    # the mark is left to run out: what could not be removed is not extracted meanwhile
    assert side.s3.text(side.prefix + MARK) is not None
    _settled(agent_id)


def test_an_environment_that_could_not_be_ended_keeps_the_mark(client, side, caplog):
    agent_id = make_active_agent(method="container", name="late-stop-not-ended")
    side.end_fails = True
    caplog.set_level(logging.WARNING, logger="app.services.stopped_record")
    _send_and_stop(client, side, agent_id, "Write an article in three parts.", turn=1)
    _settled(agent_id)
    # what it had written by then is taken back; it may write again, so the mark stays
    assert side.record() == [("user", "Write an article in three parts.")]
    assert side.s3.text(side.prefix + MARK) is not None
    assert any("NOT ended" in r.getMessage() for r in caplog.records)


def test_the_prefix_taken_back_is_the_one_the_runtime_was_told_to_write_under(
        client, monkeypatch):
    """The whole path with nothing of ``stopped_record`` replaced: the route's own agent
    row, workspace and memory actor, read on the driver thread after the turn."""
    clock = Clock(datetime.now(UTC))
    s3 = VersionedS3(clock)
    agent_side = AgentSide(s3, clock)
    monkeypatch.setattr(chat_service, "invoke_agent_events", agent_side.runtime)
    monkeypatch.setattr(chat_router, "stop_agent_session", agent_side.end_environment)

    def only_s3(self, service, cache_token=None, **cfg):
        assert service == "s3"
        return s3

    monkeypatch.setattr(WorkspaceContext, "client", only_s3)
    set_default_resources(RESOURCES)
    agent_id = make_active_agent(method="container", name="late-stop-real-prefix")
    _send(client, agent_id, "hello")

    _send_and_stop(client, agent_side, agent_id, "Write an article in three parts.", turn=2)
    _settled(agent_id)

    assert agent_side.prefix.startswith(f"memory/{STORE}/{agent_id}__")
    assert agent_side.prefix.endswith(f"/session_{SID}/")
    assert agent_side.record() == [
        ("user", "hello"), ("assistant", "ok"),
        ("user", "Write an article in three parts."),
    ]
    assert len(s3.keys(agent_side.prefix + "events/")) == 1     # the earlier turn's
    assert s3.text(agent_side.prefix + MARK) is None


def test_an_agent_that_keeps_nothing_here_and_cannot_be_ended_is_left_no_mark(client, side):
    """An imported Harness has no environment to end and writes nothing under the
    platform's memory prefix: a mark left behind would be the only object of a session
    the Memory page then lists."""
    agent_id = make_active_agent(method="container", name="stop-keeps-nothing-here")
    side.end_fails = True
    side.writes_here = False
    _send_and_stop(client, side, agent_id, "Write an article in three parts.", turn=1)
    _settled(agent_id)
    assert side.s3.log == []
    assert ("put", side.prefix + MARK) in side.s3.calls      # it was marked meanwhile


# ---------------------------------------------------------------------------
# the record itself
# ---------------------------------------------------------------------------


def _world() -> tuple[VersionedS3, Clock, dict[str, str]]:
    """Four prefixes that look alike: the stopped conversation, another conversation of
    the same person, another person's, and the same conversation id under another agent."""
    clock = Clock()
    s3 = VersionedS3(clock, page=3)
    prefixes = {
        "mine": _prefix("agent-a__ada", "conv-1"),
        "my other conversation": _prefix("agent-a__ada", "conv-10"),
        "another person": _prefix("agent-a__bob", "conv-1"),
        "another agent": _prefix("agent-b__ada", "conv-1"),
        "another store": _prefix("agent-a__ada", "conv-1", store="other-store"),
    }
    return s3, clock, prefixes


def _turn(s3: VersionedS3, prefix: str, n: int, text: str) -> None:
    for i, role in ((n, "user"), (n + 1, "assistant")):
        s3.put_object(Bucket=BUCKET, Key=prefix + _message(i), Body=f"{role}: {text}".encode())
        s3.put_object(Bucket=BUCKET, Key=prefix + STATE, Body=f"{i + 1} messages".encode())
    s3.put_object(Bucket=BUCKET, Key=prefix + f"events/{text}.json", Body=text.encode())
    s3.put_object(Bucket=BUCKET, Key=prefix + MIRROR, Body=f"log up to {text}".encode())


def test_only_the_stopped_conversation_and_only_from_the_stop_on():
    s3, clock, prefixes = _world()
    for prefix in prefixes.values():
        _turn(s3, prefix, 0, "an earlier turn")
    started = clock.tick(60)
    s3.put_object(Bucket=BUCKET, Key=prefixes["mine"] + _message(2), Body=b"user: question")
    s3.put_object(Bucket=BUCKET, Key=prefixes["mine"] + STATE, Body=b"3 messages")
    stopped = clock.tick(9)
    before = {name: s3.snapshot(prefix) for name, prefix in prefixes.items()}
    clock.tick(8)
    for prefix in prefixes.values():   # everybody writes while the ending is in flight
        _turn(s3, prefix, 3 if prefix == prefixes["mine"] else 2, "written after the stop")
    after = {name: s3.snapshot(prefix) for name, prefix in prefixes.items()}
    record = AgentRecord(s3, BUCKET, [prefixes["mine"]], clock)
    turn = StoppedTurn("conv-1", started, stopped)
    record.announce(turn)

    done = record.settle(turn, ended=True)

    assert (done.removed, done.left, done.refused, done.versions) == (6, 0, 0, True)
    # the stopped conversation is exactly what it was at the stop …
    assert s3.snapshot(prefixes["mine"]) == before["mine"]
    assert s3.text(prefixes["mine"] + STATE) == "3 messages"
    assert s3.text(prefixes["mine"] + MIRROR) == "log up to an earlier turn"
    # … and everything else kept what it wrote meanwhile, version for version
    for name in set(prefixes) - {"mine"}:
        assert s3.snapshot(prefixes[name]) == after[name], name
    # nothing was listed or deleted outside the one prefix
    touched = {key for kind, key in s3.calls if kind in ("list", "list-versions", "delete")}
    assert all(key.startswith(prefixes["mine"]) for key in touched), touched


def test_a_delete_the_agent_made_after_the_stop_is_undone():
    s3, clock, prefixes = _world()
    mine = prefixes["mine"]
    _turn(s3, mine, 0, "an earlier turn")
    started = clock.tick(60)
    stopped = clock.tick(5)
    clock.tick(8)
    s3.delete_objects(Bucket=BUCKET, Delete={"Objects": [{"Key": mine + MIRROR}]})
    assert s3.text(mine + MIRROR) is None
    record = AgentRecord(s3, BUCKET, [mine], clock)

    record.settle(StoppedTurn("conv-1", started, stopped), ended=True)

    assert s3.text(mine + MIRROR) == "log up to an earlier turn"


@pytest.mark.parametrize("start,stop,kept_until", [
    # the second of the stop and the one before it go; nothing before the turn began does
    ("09:00:10.200", "09:00:20.900", "09:00:18"),
    # a turn stopped in the second it started: the earlier turn's last second is not its own
    ("09:00:10.200", "09:00:10.900", "09:00:10"),
    ("09:00:10.200", "09:00:11.100", "09:00:10"),
])
def test_where_the_cut_falls(start, stop, kept_until):
    def at(clock_text: str) -> datetime:
        return datetime.fromisoformat(f"2026-12-04T{clock_text}+00:00")

    turn = StoppedTurn("s", at(start), at(stop))
    assert turn.cut == at(kept_until) + timedelta(seconds=1)
    assert turn.cut.microsecond == 0


def test_an_earlier_turn_that_ended_in_the_second_this_one_started_is_kept():
    s3, clock, prefixes = _world()
    mine = prefixes["mine"]
    clock.at = T0.replace(microsecond=100_000)
    _turn(s3, mine, 0, "finished just now")
    started = clock.tick(0.3)                      # the same second
    s3.put_object(Bucket=BUCKET, Key=mine + _message(2), Body=b"user: next")
    stopped = clock.tick(0.4)                      # … and stopped in it
    whole = s3.snapshot(mine)
    clock.tick(8)
    _turn(s3, mine, 3, "written after the stop")

    AgentRecord(s3, BUCKET, [mine], clock).settle(
        StoppedTurn("conv-1", started, stopped), ended=True)

    assert s3.snapshot(mine) == whole


def test_without_the_right_to_read_versions_only_what_is_written_once_is_removed():
    s3, clock, prefixes = _world()
    s3.versions = False
    mine = prefixes["mine"]
    _turn(s3, mine, 0, "an earlier turn")
    started = clock.tick(60)
    stopped = clock.tick(9)
    clock.tick(8)
    _turn(s3, mine, 2, "written after the stop")
    others = {n: s3.snapshot(p) for n, p in prefixes.items() if n != "mine"}
    record = AgentRecord(s3, BUCKET, [mine], clock)
    turn = StoppedTurn("conv-1", started, stopped)
    record.announce(turn)

    done = record.settle(turn, ended=True)

    # the late messages and the late event are gone for every reader
    assert s3.keys(mine + "agents/agent_default/messages/") == [
        mine + _message(0), mine + _message(1)]
    assert s3.keys(mine + "events/") == [mine + "events/an earlier turn.json"]
    # the two overwritten files cannot be put back: they are left, and counted
    assert (done.removed, done.left, done.versions, done.whole) == (3, 2, False, False)
    assert s3.text(mine + MIRROR) == "log up to written after the stop"
    # the mark keeps EVENTS from being extracted, and no late event is left: it goes
    assert s3.text(mine + MARK) is None
    assert {n: s3.snapshot(p) for n, p in prefixes.items() if n != "mine"} == others


def test_a_delete_s3_refused_is_counted_and_the_mark_stays():
    s3, clock, prefixes = _world()
    mine = prefixes["mine"]
    _turn(s3, mine, 0, "an earlier turn")
    started = clock.tick(60)
    stopped = clock.tick(9)
    clock.tick(8)
    _turn(s3, mine, 2, "written after the stop")
    record = AgentRecord(s3, BUCKET, [mine], clock)
    turn = StoppedTurn("conv-1", started, stopped)
    record.announce(turn)
    s3.refuses = "/events/"

    done = record.settle(turn, ended=True)

    # the late event is still there: the mark goes on keeping it from being extracted
    assert (done.removed, done.refused, done.whole) == (5, 1, False)
    assert s3.text(mine + "events/written after the stop.json") is not None
    assert s3.text(mine + MARK) is not None


def test_the_mark_says_from_when_and_until_when():
    s3, clock, prefixes = _world()
    record = AgentRecord(s3, BUCKET, [prefixes["mine"]], clock)
    started, stopped = clock.tick(1), clock.tick(30)
    turn = StoppedTurn("conv-1", started, stopped)

    record.announce(turn)

    mark = json.loads(s3.text(prefixes["mine"] + MARK))
    assert datetime.fromisoformat(mark["cut"]) == turn.cut
    assert datetime.fromisoformat(mark["until"]) == stopped + timedelta(
        seconds=stopped_record.MARK_TTL_S)
    # the mark itself is never taken back, and is removed whole when the stop is settled
    record.settle(turn, ended=True)
    assert s3.snapshot(prefixes["mine"] + MARK) == []


def test_only_a_session_prefix_is_ever_rolled_back():
    s3, clock, _ = _world()
    for prefix in ("", "memory/", f"memory/{STORE}/agent-a__ada/"):
        with pytest.raises(ValueError):
            AgentRecord(s3, BUCKET, [prefix], clock).settle(
                StoppedTurn("s", T0, T0 + timedelta(seconds=5)), ended=True)
    assert not s3.calls


# ---------------------------------------------------------------------------
# which prefixes are a conversation's
# ---------------------------------------------------------------------------

def _agent(spec: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(id="agent-a", spec=spec if spec is not None else {})


@pytest.fixture
def workspace(monkeypatch):
    s3 = VersionedS3()
    def client(self, service, cache_token=None, **cfg):
        # bounded: the conversation's next turn waits for these calls
        assert service == "s3" and cfg["config"].read_timeout <= 10
        assert cfg["config"].retries["max_attempts"] <= 2
        return s3

    monkeypatch.setattr(WorkspaceContext, "client", client)
    monkeypatch.setattr(principal_mint, "carrier_on", lambda agent: False)
    return WorkspaceContext(account_id="111122223333", region="cn-northwest-1",
                            resources=dict(RESOURCES), id="default")


def test_the_prefix_is_the_turns_own_actor_and_session(workspace):
    actor = memory_backend.scoped_actor("agent-a", "ada")
    record = stopped_record.for_turn(_agent(), workspace, actor, "conv-1")
    assert record._bucket == BUCKET
    assert record._prefixes == [f"memory/{STORE}/{actor}/session_conv-1/"]


def test_a_pinned_store_and_the_derived_runtime_sessions_are_followed(workspace, monkeypatch):
    monkeypatch.setattr(principal_mint, "carrier_on", lambda agent: True)
    monkeypatch.setattr(principal_mint, "runtime_sessions_for",
                        lambda agent_id, sid: ["lpp-1", sid, "lpp-2"])
    agent = _agent({"memory": {"short_term": True, "memory_id": "pinned-store"}})
    record = stopped_record.for_turn(agent, workspace, "agent-a__ada", "conv-1")
    assert record._prefixes == [
        f"memory/pinned-store/agent-a__ada/session_{sid}/"
        for sid in ("conv-1", "lpp-1", "lpp-2")]


@pytest.mark.parametrize("spec,resources,actor,session", [
    # deployed without memory: its record is in the environment and ends with it
    ({"memory": {"short_term": False, "long_term": False}}, RESOURCES, "agent-a__ada", "c"),
    # a workspace without the memory substrate
    ({}, {"artifacts_bucket": BUCKET}, "agent-a__ada", "c"),
    # an id that would leave the session's prefix
    ({}, RESOURCES, "agent-a__ada", "../conv"),
    ({}, RESOURCES, "a/b", "c"),
    ({}, RESOURCES, "", "c"),
])
def test_no_record_is_reached_for(workspace, spec, resources, actor, session):
    workspace = WorkspaceContext(account_id="111122223333", region="cn-northwest-1",
                                 resources=dict(resources), id="default")
    assert stopped_record.for_turn(_agent(spec), workspace, actor, session) is None
