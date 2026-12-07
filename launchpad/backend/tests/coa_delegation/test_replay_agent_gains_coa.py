# ruff: noqa: F811 — pytest fixtures are imported explicitly
"""A replay reaches COA as the person who started it or is not sent (amendment 16) — never
under COA's service identity (COA refuses a ``tools/call`` of its target that carries no
``coa/user-token``, ``coa_mcp/end_user.py``): an agent
that starts reaching COA under a running job, and a peer reached over A2A.
"""

from __future__ import annotations

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app.core.db import SessionLocal
from app.models.ledger import Agent
from app.services import coa_delegation, eval_tokens
from app.services.strands_eval import principal_tokens as worker_tokens
from tests.coa_delegation.conftest import COA_REF, HR_REF, make_agent, signed_in
from tests.coa_delegation.test_replay import (  # noqa: F401
    WS,
    _file,
    _prepare,
    initiator_of,
    sealed_gateway,
)
from tests.policy_principal.test_eval_tokens import _row, s3  # noqa: F401

SID = "r" * 40


class _Sink:
    """What ``principal_tokens.for_sink`` needs of a job sink: the job id and the store."""

    def __init__(self, s3, job_id: str) -> None:
        import types

        self.job = types.SimpleNamespace(job_id=job_id)
        self._s3 = s3

    def read_object(self, key):
        return self._s3.objects.get(key)


def _redeploy_with_coa_tools(agent_id: str) -> None:
    """What a redeploy that adds the COA target's tools leaves in the ledger."""
    db = SessionLocal()
    try:
        row = db.get(Agent, agent_id)
        row.spec = {**row.spec, "tools": [HR_REF, COA_REF]}
        flag_modified(row, "spec")
        db.commit()
    finally:
        db.close()


def _sent_meta(job, s3) -> dict:
    """``payload.launchpad`` of the next turn the worker would send for ``job``."""
    tokens = worker_tokens.for_sink(job.spec, _Sink(s3, job.job_id))
    session = worker_tokens.with_identity(
        {"session_id": SID, "launchpad_meta": None}, tokens, job_id=job.job_id)
    return dict(session.get("launchpad_meta") or {})


# The job's watcher asks on every poll whether the target now needs a part the job was not
# issued, and ends it.
def test_an_agent_that_starts_reaching_coa_under_a_job_is_not_replayed_without_a_user(
        browser, provider, admin, carrier_on, s3):
    """The mirror image of ``test_an_agent_that_stops_reaching_coa_under_a_job_ends_its_
    credential``: the job was prepared while the agent declared no COA tool (the marker
    says ``coa: false``), then the agent is redeployed with one. Every later turn of the
    job goes to the new version. The rule says such a turn carries the initiator's token or
    is not sent."""
    user = signed_in(browser, provider, admin)
    agent = make_agent(tools=[HR_REF])
    job, marker = _prepare(agent, initiator_of(user))
    assert marker == {"principal": True, "coa": False}
    assert "coa" not in _file(s3)

    _redeploy_with_coa_tools(agent.id)
    db = SessionLocal()
    try:
        now_reaches = coa_delegation.reaches_coa(db.get(Agent, agent.id), WS)
    finally:
        db.close()
    assert now_reaches is True  # a person's own turn would carry their token from here on

    eval_tokens.refresh(WS, job.job_id)  # the watcher's next due poll
    row = _row(job.job_id)
    ended = (row is not None and row.ended is not None) or "ended" in _file(s3)
    try:
        meta = _sent_meta(job, s3)
    except worker_tokens.ReplayIdentityError:
        return  # refused: what the rule promises
    assert ended or "coa" in meta, (
        "the turn is sent with a principal token and NO COA delegation: the agent's call "
        "to the COA target carries no user token")


def test_a_peer_reached_over_a2a_is_not_what_decides_the_refusal(
        browser, provider, admin, carrier_on, sealed_gateway, s3):
    """Whether
    a replay needs the initiator's COA token is read off the TESTED agent's own spec. An
    agent that declares no COA tool but delegates over A2A to one that does is replayed
    with ``coa: false`` — also by the built-in administrator, whom a replay of the peer
    itself refuses — and the peer's COA calls carry no user (``agent_to_agent``)."""
    signed_in(browser, provider, admin)
    peer = make_agent(name="data-peer")  # declares the COA tools
    front = make_agent(name="front-desk", tools=[
        {"type": "a2a", "name": "data-peer", "config": {"agent_id": peer.id}}])
    builtin = eval_tokens.Initiator(username="operator", role="admin")
    with pytest.raises(eval_tokens.ReplayRefused) as refused:
        _prepare(peer, builtin, job_id="run-peer")
    assert refused.value.code == coa_delegation.REPLAY_NO_IDENTITY
    job, marker = _prepare(front, builtin, job_id="run-front")
    assert marker is not None and marker["coa"] is False
    assert "coa" not in _sent_meta(job, s3)
