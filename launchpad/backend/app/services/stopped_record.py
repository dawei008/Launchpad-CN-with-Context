"""The agent's own record of a turn its user stopped.

"Stop generating" ends a turn where the person reads it: the page keeps what had streamed.
The agent's side does not stop there. A closed response does not stop an agent (the
AgentCore SDK runs an entrypoint to its end whoever reads), and ending the runtime
session's environment takes about ten seconds in which it keeps running. A runtime writes
its record of a turn when the answer is FINISHED — the session record (one object per
message), the short-term event, the message that starts long-term extraction — so an
answer that had less than those seconds left was finished and recorded after the stop.
Left at that, an agent asked "did you finish?" says yes and quotes an ending the person
never saw: the whole answer is in its memory.

What the hub does about it, in the order of a stop (``chat_turns._stopped_agent_side``):

1. ``announce`` — a mark is written under the conversation's memory prefix
   (``…/session_<id>/stopping.json``). The extraction function reads it: an event written
   from the mark's ``cut`` on is not extracted while the mark is there
   (``lambdas/memory_extractor``; the message is redelivered, never dropped).
2. the environment is ended (the entrance's ``on_stopped``) — after it nothing writes.
3. ``settle`` — the conversation's memory prefix is taken back to what it was at ``cut``:
   every object VERSION written from then on is removed. An object that did not exist is
   gone (the late answer in the session record, the late event), one that was overwritten
   has its earlier content again (a mirrored session log, the agent's state file). Then the
   mark is removed. The event is gone by then, so its extraction message finds nothing.

All of it is over before the conversation's next turn reaches the runtime: the ending's
announcement (``chat_turns._ENDINGS``) is withdrawn only after ``settle`` has returned.

``cut`` is a whole second on S3's clock (a listing tells a version's time to the second):
one second before the second of the stop — what was written in the stop's own second, or
just before it while its last words were still on their way to the page, goes too — and
never earlier than the second after the turn started: an earlier turn's record is not this
stop's to touch. Erring towards removing is the safe side: what the person saw of the
stopped answer is carried to the next turn in words (``stopped_turns``).

Scope, each a deliberate limit:

* one conversation: the prefixes of its own session id and of the runtime sessions derived
  from it, under the turn's own memory actor (``<agent>__<person>``) — never a listing
  above a session;
* object versions need ``s3:ListBucketVersions`` and a bucket with versioning on (the
  environment's own bucket: both; a workspace role without that action: neither is
  assumed). Without them only objects that are written once — a message of the session
  record, an event — are removed, by their plain key; an overwritten file (a mirrored
  session log, the agent's state file) is left as it is and counted (``left``);
* an agent that keeps its record anywhere else (its own code, its own store) is not
  reached, and neither is a record kept in the environment's memory when the environment
  could not be ended;
* never raises: the turn is over, and the next one is sent whatever happened here — with
  the note, and with one WARNING line saying what was not done.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.config import Config
from botocore.exceptions import ClientError

from app.core.errors import redacted_error
from app.core.paging import S3_LIST, pages
from app.models.ledger import Agent
from app.services import memory_backend, memory_selfhosted, principal_mint
from app.services.workspace import WorkspaceContext

logger = logging.getLogger(__name__)

MARK = "stopping.json"
# How long a mark nobody removed keeps an event from being extracted: far longer than an
# ending takes (`chat_turns.STOP_SETTLE_S`), short enough that a hub that died in the
# middle of one does not switch a conversation's long-term memory off.
MARK_TTL_S = 900
# Written once, never rewritten: these may be removed by their plain key where object
# versions cannot be read. Everything else under a session is a file that is overwritten.
_WRITTEN_ONCE = ("/events/", "/messages/message_")
_DELETE_BATCH = 1000
# The conversation's next turn waits for this work (`chat_turns._ENDINGS`), so every call
# here gives up in seconds, not in botocore's default minutes.
_S3_CONFIG = Config(connect_timeout=3, read_timeout=10,
                    retries={"max_attempts": 2, "mode": "standard"})
_NO_VERSIONS = {"AccessDenied", "AccessDeniedException", "NotImplemented",
                "MethodNotAllowed"}


@dataclass(frozen=True)
class StoppedTurn:
    """One stopped turn, as its driver saw it (the hub's clock, UTC)."""

    session_id: str
    started_at: datetime
    stopped_at: datetime

    @property
    def cut(self) -> datetime:
        """From this second on, what the agent's side wrote is not kept."""
        return max(_second(self.stopped_at) - timedelta(seconds=1),
                   _second(self.started_at) + timedelta(seconds=1))


def _second(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).replace(microsecond=0)


@dataclass
class Settled:
    """What ``settle`` did: versions ``removed``, overwritten files ``left`` as they are
    (no versions to go back to), keys S3 ``refused``."""

    removed: int = 0
    left: int = 0
    refused: int = 0
    versions: bool = True
    held: int = 0  # what the prefixes hold besides the mark, before anything was removed

    @property
    def whole(self) -> bool:
        return not self.left and not self.refused


class AgentRecord:
    """The memory prefixes of ONE conversation of one agent, and the two things a stop does
    to them. Built by the entrance, which knows whose turn it is (``for_turn``)."""

    def __init__(self, s3: Any, bucket: str, prefixes: list[str],
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> None:
        self._s3 = s3
        self._bucket = bucket
        self._prefixes = prefixes
        self._clock = clock

    # -- the mark ------------------------------------------------------------------

    def announce(self, turn: StoppedTurn) -> None:
        body = json.dumps({
            "cut": turn.cut.isoformat(),
            "until": (self._clock() + timedelta(seconds=MARK_TTL_S)).isoformat(),
        }).encode()
        for prefix in self._prefixes:
            self._s3.put_object(Bucket=self._bucket, Key=prefix + MARK, Body=body,
                                ContentType="application/json")

    # -- the rollback --------------------------------------------------------------

    def settle(self, turn: StoppedTurn, *, ended: bool) -> Settled:
        """Take every prefix back to ``turn.cut`` and remove the mark. The mark is what
        keeps a late EVENT from being extracted, so it stays — to run out on its own —
        while one may still be there: the environment was not ended (it may still write),
        or S3 refused a delete. An overwritten file that was left does not keep it: events
        are written once, and those are gone. Neither does an environment that was not
        ended when the prefixes hold nothing at all: that agent keeps no record here (an
        imported Harness, its own store), and a mark left behind would be the only object
        of a session the Memory page then lists."""
        done = Settled()
        for prefix in self._prefixes:
            self._roll_back(prefix, turn.cut, done)
        if (ended or not done.held) and not done.refused:
            for prefix in self._prefixes:
                self._remove_mark(prefix, done.versions)
        return done

    def _roll_back(self, prefix: str, cut: datetime, done: Settled) -> None:
        if not prefix.endswith("/") or "/session_" not in prefix:
            raise ValueError("refusing to roll back anything but one session's prefix")
        late: list[dict[str, str]] = []
        try:
            for entry in _versions(self._s3, self._bucket, prefix):
                if entry["Key"] == prefix + MARK:
                    continue
                done.held += 1
                if _second(entry["LastModified"]) < cut:
                    continue
                version = entry.get("VersionId")
                if version and version != "null":
                    late.append({"Key": entry["Key"], "VersionId": version})
                elif _written_once(entry["Key"]):
                    late.append({"Key": entry["Key"]})
                else:
                    done.left += 1
        except ClientError as exc:
            if _code(exc) not in _NO_VERSIONS:
                raise
            # no right to read versions: what was written once goes by its plain key
            done.versions = False
            late = []
            for page in pages(self._s3.list_objects_v2,
                              {"Bucket": self._bucket, "Prefix": prefix}, **S3_LIST):
                for entry in page.get("Contents") or []:
                    if entry["Key"] == prefix + MARK:
                        continue
                    done.held += 1
                    if _second(entry["LastModified"]) < cut:
                        continue
                    if _written_once(entry["Key"]):
                        late.append({"Key": entry["Key"]})
                    else:
                        done.left += 1
        self._delete(late, done)

    def _delete(self, objects: list[dict[str, str]], done: Settled) -> None:
        for start in range(0, len(objects), _DELETE_BATCH):
            batch = objects[start:start + _DELETE_BATCH]
            answer = self._s3.delete_objects(
                Bucket=self._bucket, Delete={"Objects": batch, "Quiet": True}) or {}
            refused = len(answer.get("Errors") or [])
            done.refused += refused
            done.removed += len(batch) - refused

    def _remove_mark(self, prefix: str, versions: bool) -> None:
        key = prefix + MARK
        objects = [{"Key": key}]
        if versions:
            objects = [{"Key": key, "VersionId": e["VersionId"]}
                       for e in _versions(self._s3, self._bucket, key)
                       if e["Key"] == key and e.get("VersionId") not in (None, "null")
                       ] or objects
        self._s3.delete_objects(Bucket=self._bucket, Delete={"Objects": objects, "Quiet": True})


def _written_once(key: str) -> bool:
    return any(part in key for part in _WRITTEN_ONCE)


def _code(exc: ClientError) -> str:
    return str((exc.response.get("Error") or {}).get("Code") or "")


def _versions(s3: Any, bucket: str, prefix: str) -> Iterator[Mapping[str, Any]]:
    """Every object version and delete marker under ``prefix``. The listing's two
    next-page tokens travel as one through the backend's one paging loop."""

    def call(Marker: str | None = None, **request: Any) -> Mapping[str, Any]:
        if Marker:
            key, _, version = Marker.partition("\n")
            request["KeyMarker"] = key
            if version:
                request["VersionIdMarker"] = version
        page = dict(s3.list_object_versions(**request))
        if page.get("IsTruncated"):
            page["Marker"] = "\n".join((str(page.get("NextKeyMarker") or ""),
                                        str(page.get("NextVersionIdMarker") or "")))
        return page

    for page in pages(call, {"Bucket": bucket, "Prefix": prefix},
                      send="Marker", read="Marker", more="IsTruncated"):
        yield from page.get("Versions") or []
        yield from page.get("DeleteMarkers") or []


# ---------------------------------------------------------------------------
# the entrance's side
# ---------------------------------------------------------------------------


def for_turn(agent: Agent, workspace: WorkspaceContext, memory_actor: str, session_id: str,
             ) -> AgentRecord | None:
    """The record of this conversation on the agent's side, where the hub can reach it:
    ``None`` for an agent deployed without memory (its record lives in the environment and
    ends with it) and for a workspace without the memory substrate."""
    memory = (agent.spec or {}).get("memory") or {}
    # the spec's own defaults (`schemas.agent.MemoryConfig`): short-term on, long-term off
    if not (memory.get("short_term", True) or memory.get("long_term", False)):
        return None
    if not memory_selfhosted.has_substrate(workspace):
        return None
    substrate = memory_selfhosted.substrate_for(workspace)
    store = memory_backend.spec_memory_id(agent.spec) or substrate.store_id
    sessions = [session_id]
    if principal_mint.carrier_on(agent):
        # each principal of the conversation ran in a runtime session of its own, and the
        # runtime keeps its record under THAT id (`invoke.stop_agent_session` ends them all)
        sessions += [s for s in principal_mint.runtime_sessions_for(agent.id, session_id)
                     if s != session_id]
    if any(not _safe(part) for part in (store, memory_actor, *sessions)):
        return None
    root = f"{substrate.prefix.strip('/') or 'memory'}/{store}/{memory_actor}"
    return AgentRecord(workspace.client("s3", cache_token="stopped-record", config=_S3_CONFIG),
                       substrate.bucket,
                       [f"{root}/session_{sid}/" for sid in sessions])


def _safe(part: str) -> bool:
    return bool(part) and "/" not in part and ".." not in part


class Stop:
    """What ``chat_turns`` calls around the end of a stopped turn's environment. Every step
    is best effort: nothing here keeps a turn from ending or the next one from starting."""

    def __init__(self, record: Callable[[], AgentRecord | None], key: str) -> None:
        self._build = record
        self._key = key
        self._record: AgentRecord | None = None

    def announce(self, turn: StoppedTurn) -> None:
        try:
            self._record = self._build()
            if self._record is not None:
                self._record.announce(turn)
        except Exception as exc:  # noqa: BLE001 — the turn ends whatever S3 says
            logger.warning("chat: stopped turn %s: the stop was not marked on the agent's "
                           "side (a late event may be extracted): %s",
                           self._key, redacted_error(exc))

    def settle(self, turn: StoppedTurn, *, ended: bool) -> Settled | None:
        if self._record is None:
            return None
        try:
            done = self._record.settle(turn, ended=ended)
        except Exception as exc:  # noqa: BLE001
            logger.warning("chat: stopped turn %s: the agent's record was not taken back to "
                           "the stop (the next turn is sent with the note only): %s",
                           self._key, redacted_error(exc))
            return None
        if done.removed or not done.whole or not ended:
            logger.log(
                logging.INFO if done.whole and ended else logging.WARNING,
                "chat: stopped turn %s: agent's record taken back to the stop — %d written "
                "after it removed, %d overwritten file(s) left as they are, %d refused by "
                "S3, object versions %s, environment %s",
                self._key, done.removed, done.left, done.refused,
                "read" if done.versions else "not readable",
                "ended" if ended else "NOT ended (it may still write)",
            )
        return done
