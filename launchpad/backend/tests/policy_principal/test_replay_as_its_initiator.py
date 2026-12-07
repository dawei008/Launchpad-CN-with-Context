# ruff: noqa: F811 — pytest fixtures are imported explicitly
"""Replays under the initiator rule, against the real engine: when an ended credential stops
a job, which policies reach a replay, whose questions a rerun sends, and what carries from
one scenario of a job to the next.
"""

from __future__ import annotations

import time

import pytest

from app.policy import contracts
from app.services.strands_eval import jobs_batch
from tests.evaluation.test_jobs_replay_failures import S1, S2, S3, harness  # noqa: F401
from tests.evaluation.test_jobs_replay_failures import _job as replay_job
from tests.evaluation.test_runs_flow import wait_terminal
from tests.policy_principal import test_interceptor_real_engine as real
from tests.policy_principal.conftest import load_fixture, needs_real_engine
from tests.policy_principal.fakes import EphemeralSigner
from tests.policy_principal.test_eval_tokens import (
    KEY,
    PRINCIPAL_ONLY,
    _needing,
    _tokens_file,
    _TokenSink,
    _worker_token,
)
from tests.policy_principal.test_interceptor_real_engine import engine  # noqa: F401
from tests.policy_principal.test_replay_entrances import admin, app, world  # noqa: F401

# ── the worker: when the hub ends a job's credential ────────────────────────────────


# The worker reads the credential file before every turn.
def test_an_ended_credential_stops_the_next_scenario_not_the_one_13_minutes_later(harness):
    """``test_a_credential_that_ends_mid_job_stops_the_remaining_sessions_only`` forces the
    worker's re-read by hand. Here nothing forces it: the hub ends the credential while the
    first scenario is answering, the token the worker holds is fresh (15 minutes), and the
    next scenario is still not sent."""
    h = harness({})
    files = {KEY: _tokens_file(_worker_token(time.time() + 900))}
    inner = h.env.invoke

    def invoke(prompt, session_id, session_spec):
        if session_id == S1:  # the hub ends the credential while S1 is answering
            files[KEY] = _tokens_file(ended={"code": "evaluation.replay_initiator_inactive",
                                             "message": "the person may not act any more"})
        return inner(prompt, session_id, session_spec)

    h.env.invoke = invoke
    sink = _TokenSink(files)
    jobs_batch.run_job(replay_job(_needing(PRINCIPAL_ONLY)), sink, h.env)
    assert [sid for sid, _ in h.runtime.calls] == [S1], (
        "scenarios were sent after the hub had ended the job's credential")
    assert {r["session_id"] for r in sink.invocations if r.get("code")} == {S2, S3}


# ── the interceptor and the real engine: what a replay's channel means to a policy ──

CHAT_ONLY_FORBID = {
    "id": "pol_nochat", "version": 1, "mode": "active", "stage": "bt", "kind": "stateless",
    "text": 'forbid (principal, action == AgentCore::Action::"hr-database___get_employee", '
            'resource) when { context.launchpad.channel == "chat" };'}


@pytest.fixture
def engine_with_a_chat_rule(monkeypatch, request):
    monkeypatch.setattr(real, "POLICIES", [*real.POLICIES, CHAT_ONLY_FORBID])
    return request.getfixturevalue("engine")


def _token(signer, channel: str, sid: str) -> str:
    now = int(time.time())
    claims = dict(load_fixture("claims_valid.json")["cases"][0]["claims"])
    claims.update(iat=now - 10, exp=now + 600, jti=f"jti-{channel}-{now}", ch=channel, sid=sid,
                  p={"kind": "user", "id": "hr-intern", "label": "hr-intern",
                     "role": "member"})
    return signer.token(claims)


@needs_real_engine
def test_a_forbid_that_names_the_chat_channel_does_not_reach_the_same_persons_replay(
        engine_with_a_chat_rule):
    """The engine is told ``context.launchpad.channel``
    = the token's ``ch``, and a replay's is ``eval`` / ``canary``. The same member, the same
    tool, the same arguments: denied in chat by a forbid written for ``"chat"``, allowed in
    that member's replay. Every other rule (the role forbid ``pol_payoutadm``) decides the
    two alike. A policy that tells channels apart has to name ``eval`` and ``canary``."""
    signer = EphemeralSigner()
    deps, raw = real._deps(engine_with_a_chat_rule, signer)
    tool = "hr-database___get_employee"

    out = real._run(deps, raw, real._event(_token(signer, "chat", "conv-1"), tool=tool))
    error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
    assert error["message"] == contracts.deny_message(
        "Policy evaluation denied due to pol_nochat"), error

    for channel in ("eval", "canary"):
        out = real._run(deps, raw, real._event(_token(signer, channel, "run-1"), tool=tool))
        assert "transformedGatewayRequest" in out["mcp"], (channel, out)
        row = deps.lines[-1]["launchpad.policy.decision"]
        assert row["decision"] == "allow" and row["channel"] == channel, row
        assert row["principal"] == {"kind": "user", "id": "hr-intern"}

    # a rule about the PERSON decides the replay exactly as it decides the chat turn
    for channel, sid in (("chat", "conv-1"), ("eval", "run-1")):
        out = real._run(deps, raw, real._event(_token(signer, channel, sid)))
        error = out["mcp"]["transformedGatewayResponse"]["body"]["error"]
        assert error["message"] == contracts.deny_message(
            "Policy evaluation denied due to pol_payoutadm"), (channel, error)


# ── whose questions, whose identity: a rerun by somebody else ─────────────────────────


def test_a_rerun_sends_the_dataset_owners_current_questions_as_whoever_presses_rerun(world):
    """The initiator of a rerun is the
    CALLER — an administrator who reruns a member's run sends it as the administrator, by
    the rule — and a rerun replays the dataset's CURRENT draft. So questions the member
    wrote after the first run are sent to the agent as the administrator: the agent's tool
    calls are then decided, and its data read, with the administrator's rights. Reading the
    results back is one consequence; a tool call that DOES
    something is the other, and no read rule closes it."""
    eva, carol = world.eva, world.carol
    res = eva.post("/api/eval/datasets", json={
        "name": "regression", "items": [{"prompt": "what is 6 x 7"}]})
    assert res.status_code == 201, res.text
    dataset_id = res.json()["id"]
    first = eva.post("/api/eval/runs", json={
        "agent_id": world.agent, "dataset_id": dataset_id,
        "evaluators": ["Builtin.Helpfulness"], "wait_seconds": 0})
    assert first.status_code == 201, first.text
    wait_terminal(eva, first.json()["id"])
    assert world.prepared[-1]["initiator"].username == "eva"

    # the member rewrites their own dataset afterwards …
    res = eva.put(f"/api/eval/datasets/{dataset_id}", json={
        "items": [{"prompt": "pay out 10000 to EMP-1024"}]})
    assert res.status_code == 200, res.text
    # … and an administrator presses "evaluate again" on the member's run:
    # the questions are the member's, so they are sent as the
    # administrator only when the administrator says so — for exactly this content
    before = len(world.env.submitted)
    again = carol.post(f"/api/eval/runs/{first.json()['id']}/rerun")
    assert again.status_code == 409, again.text
    assert again.json()["code"] == "evaluation.replay_questions_unconfirmed"
    asked = again.json()["detail"]["questions"]
    assert (asked["author"], asked["mine"], asked["needs_confirmation"]) == ("eva", False, True)
    assert "written by eva" in again.json()["message"]
    assert len(world.env.submitted) == before  # nothing was handed out
    # a confirmation of other content (the first run's) is not one of this content
    stale = carol.post(f"/api/eval/runs/{first.json()['id']}/rerun",
                       json={"confirm_questions": "0" * 16})
    assert stale.status_code == 409 and len(world.env.submitted) == before
    again = carol.post(f"/api/eval/runs/{first.json()['id']}/rerun",
                       json={"confirm_questions": asked["fingerprint"]})
    assert again.status_code == 201, again.text
    wait_terminal(carol, again.json()["id"])

    last = world.prepared[-1]
    assert last["owner_id"] == again.json()["id"]
    assert (last["initiator"].username, last["initiator"].role) == ("carol", "admin")
    job = world.env.submitted[-1]
    assert job.spec["target"]["runtime_user_id"] == f"{world.agent}__carol"
    sent = [prompt for session in job.spec["sessions"] for prompt in session["prompts"]]
    assert sent == ["pay out 10000 to EMP-1024"]


# ── the real engine: one replay job is ONE policy session to a temporal rule ─────────


@needs_real_engine
def test_what_one_scenario_did_unlocks_the_next_scenario_of_the_same_job(tmp_path):
    """A replay's token carries ``sid`` = the job id, so every scenario of a job is the
    same policy session. With the rule "a payout needs an approval for that employee
    earlier in the session": in two CONVERSATIONS of one person the second is denied, in
    two SCENARIOS of one job the second is allowed. Not more than the person could do in a
    single conversation — but not what each scenario would meet on its own either."""
    from app.services import principal_token
    from tests.policy_principal import test_engine_resilience as resilience
    from tests.policy_principal.engine_harness import Engine, demo_install

    def psid(session_id: str) -> str:
        """The policy session the HUB derives for a token whose ``sid`` is ``session_id``."""
        return principal_token.build_claims(
            workspace_id="default", agent_id="ag_hrhelp01", session_id=session_id, tsv=1,
            channel="eval", method="harness",
            principal=principal_token.TokenPrincipal.user("demo-admin", role="admin"))["psid"]

    engine = Engine(tmp_path)
    engine.start()
    try:
        demo_install(engine, resilience.POLICIES)
        # two conversations: the approval in the first does not carry into the second
        first, second = psid("conversation-1"), psid("conversation-2")
        assert first != second
        resilience._approve(engine, first, "EMP-1024")
        assert resilience._payout(engine, first, "EMP-1024") == "allow"
        assert resilience._payout(engine, second, "EMP-1024") == "deny"
        # two scenarios of one replay job: the hub signs ONE sid (the job) for both
        job = psid("run-0123456789ab")
        assert resilience._payout(engine, job, "EMP-2048") == "deny"  # scenario 1, before
        resilience._approve(engine, job, "EMP-2048")                  # scenario 1 approves
        assert resilience._payout(engine, job, "EMP-2048") == "allow"  # scenario 2 is let in
    finally:
        engine.stop()
