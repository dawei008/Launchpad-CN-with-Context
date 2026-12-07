"""Where a replay the platform starts keeps the tested agent's memory — the ONE rule.

A turn a person sends reaches an agent through one of three entrances, and its memory
partition is ``scoped_actor(agent, <that person>)``. A replay is not a person's turn: the
evaluation worker sends a dataset's scenarios (an evaluation run, a persona scenario, the
traffic of a runtime canary, the rollouts of a prompt optimisation) to the agent's Runtime
itself. Every one of those invocations is made by ``jobs_batch._invoke``, and the partition
it names is :func:`replay_actor` and nothing else::

    <agent id>__replay-<16 hex of the job id>-<runtime session id>

* **one partition per replayed session.** A replayed session is a conversation with
  somebody the agent has never met: it recalls nothing another session, another run,
  another agent or a person left, and what it files is found by nobody else. Inside the
  session the agent keeps what it always keeps — the session snapshot, the turn events,
  whatever the extractor files from the earlier turns of the same session.
* **under the agent's own prefix** (``<agent id>__``, ``memory_backend.scoped_actor``): the
  purge that deletes an agent's memory with the agent covers it without knowing about
  replays.
* **under the job's own prefix** (:func:`replay_scope`): when the job is over the hub
  deletes everything below it (``services/replay_memory.purge_jobs``), whichever session
  ids the worker used. The tag is a fixed-length digest, so no job's prefix is the
  beginning of another job's.
* **never a person's.** A console user name is at most 32 characters of ``[A-Za-z0-9._-]``
  (``services/users._USERNAME_RE``); the part after ``<agent id>__`` here is at least 57
  (a Runtime session id is at least 33). No account can be named like a replay partition,
  so the memory pages never show one to a member as their own
  (``tests/evaluation/test_replay_partition.py`` pins both lengths). A user name can still
  BEGIN like a job's prefix (``replay-<16 hex>-`` and up to eight more characters), so a
  person's partition could lie UNDER one: the console hands out no name that begins with
  :data:`REPLAY_MARK` (``users.derive_username``), and the hub's purge deletes only names
  :func:`is_replay_actor` recognises, each by itself — never everything under a prefix.

Nothing in a job names a partition: the hub states which agent the target is
(``target.agent_id``), the worker derives the rest. A job that would invoke a target
without saying whose it is is refused — by the hub before it is dispatched
(:func:`require_target`, asked by both executors) and by the worker before the first turn
(:func:`replay_actor` raises) — never sent to a shared or default partition.

This module is shipped into the worker zip, which cannot import ``app.*``; the hub imports
it from here. Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from typing import Any

# ``memory_backend.SCOPE_SEP`` — repeated because the worker zip cannot import ``app.*``;
# a test keeps the two equal.
SCOPE_SEP = "__"
REPLAY_MARK = "replay-"
RUN_TAG_CHARS = 16
# The Runtime's floor for a session id (``agentcore/runtime.new_session_id``); it is also
# what makes a replay partition longer than any user name can be.
MIN_SESSION_CHARS = 33
# The first worker release that derives the partition; an older one sends a fixed actor.
SINCE_WORKER_VERSION = (1, 1, 0)

_AGENT_CHARS = r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
_SESSION_CHARS = rf"[A-Za-z0-9][A-Za-z0-9_-]{{{MIN_SESSION_CHARS - 1},255}}"
_AGENT_ID = re.compile(_AGENT_CHARS)
_SESSION_ID = re.compile(_SESSION_CHARS)
# the agent part as `_agent` accepts it: it never contains the separator itself, so
# `<agent>__<somebody>__replay-…` is not read as a replay partition of `<agent>__<somebody>`
_REPLAY_ACTOR = re.compile(
    rf"(?P<agent>[A-Za-z0-9](?:(?!{SCOPE_SEP})[A-Za-z0-9._-]){{0,63}})"
    rf"{re.escape(SCOPE_SEP + REPLAY_MARK)}"
    rf"(?P<run>[0-9a-f]{{{RUN_TAG_CHARS}}})-(?P<session>{_SESSION_CHARS})"
)


class ReplayPartitionError(ValueError):
    """A replay that cannot be given its own partition; it is never sent anywhere else."""

    code = "evaluation.replay_target_unscoped"


def _agent(agent_id: Any) -> str:
    value = agent_id if isinstance(agent_id, str) else ""
    if (not _AGENT_ID.fullmatch(value) or SCOPE_SEP in value or ".." in value
            or value.endswith("_")):
        raise ReplayPartitionError(
            "the replay target does not say which agent it is (target.agent_id) — a "
            "replay is only ever sent to that agent's own replay partition"
        )
    return value


def run_tag(job_id: Any) -> str:
    """The fixed-length name of one job inside a partition name."""
    value = job_id if isinstance(job_id, str) else ""
    if not value:
        raise ReplayPartitionError("a replay partition needs the id of the job that replays")
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:RUN_TAG_CHARS]


def agent_replay_prefix(agent_id: Any) -> str:
    """``<agent id>__replay-`` — every replay partition of one agent."""
    return f"{_agent(agent_id)}{SCOPE_SEP}{REPLAY_MARK}"


def replay_scope(agent_id: Any, job_id: Any) -> str:
    """``<agent id>__replay-<tag>-`` — the prefix of every partition one job replays into."""
    return f"{agent_replay_prefix(agent_id)}{run_tag(job_id)}-"


def replay_actor(agent_id: Any, job_id: Any, session_id: Any) -> str:
    """The memory partition of ONE replayed session — the ``actor_id`` of its invocations."""
    session = session_id if isinstance(session_id, str) else ""
    if not _SESSION_ID.fullmatch(session):
        raise ReplayPartitionError(
            f"a replayed session needs a Runtime session id of at least {MIN_SESSION_CHARS} "
            "characters of [A-Za-z0-9_-]"
        )
    return f"{replay_scope(agent_id, job_id)}{session}"


def is_replay_actor(actor_id: Any) -> bool:
    """Whether ``actor_id`` has the shape :func:`replay_actor` gives — a partition of the
    platform's own, never a person's."""
    return isinstance(actor_id, str) and _REPLAY_ACTOR.fullmatch(actor_id) is not None


def replays(spec: Mapping[str, Any] | None) -> bool:
    """Whether a job names a Runtime it may invoke (``target.runtime_arn``)."""
    target = (spec or {}).get("target")
    return isinstance(target, Mapping) and bool(str(target.get("runtime_arn") or "").strip())


def sends_turns(job_type: Any, spec: Mapping[str, Any] | None) -> bool:
    """Whether a worker running this job invokes the target (the worker's own defaults: a
    batch job replays unless the spec or every session says it does not; an ``optimize``
    job rolls its dataset prompts out)."""
    if not replays(spec):
        return False
    spec = spec or {}
    if job_type == "optimize":
        return bool(spec.get("dataset_prompts"))
    if job_type in ("batch_eval", "insights"):
        return bool(spec.get("replay", True)) and any(
            session.get("replay", True) for session in spec.get("sessions") or []
            if isinstance(session, Mapping))
    return False


def require_target(spec: Mapping[str, Any] | None) -> None:
    """A job that names a target Runtime says which agent it is, and names no partition."""
    target = (spec or {}).get("target")
    if not isinstance(target, Mapping):
        return
    if "actor_id" in target:
        raise ReplayPartitionError(
            "a job does not name a memory partition (target.actor_id): the worker derives "
            "it from the agent, the job and the session"
        )
    if replays(spec):
        _agent(target.get("agent_id"))


def target_actor(target: Mapping[str, Any] | None, job_id: Any, session_id: Any) -> str:
    """What the worker sends as ``actor_id`` for one turn of ``session_id`` to ``target``."""
    return replay_actor((target or {}).get("agent_id"), job_id, session_id)


def version_tuple(version: Any) -> tuple[int, ...] | None:
    """``(1, 1, 0)`` from ``"1.1.0"`` (or from a ``"1.1.0-<digest>"`` release tag)."""
    head = str(version or "").split("-", 1)[0]
    try:
        parts = tuple(int(part) for part in head.split("."))
    except ValueError:
        return None
    return parts if len(parts) == 3 else None


def worker_derives_partition(release: Any) -> bool:
    """Whether a worker of ``release`` sends :func:`replay_actor` (an older one sent one
    fixed actor for every agent and every job)."""
    version = version_tuple(release)
    return version is not None and version >= SINCE_WORKER_VERSION
