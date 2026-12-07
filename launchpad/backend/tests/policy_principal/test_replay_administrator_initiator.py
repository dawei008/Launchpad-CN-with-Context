# ruff: noqa: F811 — pytest fixtures are imported explicitly
"""An administrator's replay follows the account's state like a member's.

``_entitled`` asks the account's state of every initiator, not only of a MEMBER: the
replay with the most rights is an administrator's, and an administrator is a ``users``
row like any other (from the provider's group, or made one by hand).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.services import eval_tokens
from app.services import users as users_service
from tests.policy_principal.test_eval_tokens import (  # noqa: F401 — fixtures
    _agent,
    _file,
    _job,
    _patch_user,
    _person,
    _prepare,
    _row,
    on,
    s3,
    ws,
)
from tests.policy_principal.test_mint_entrances import kms  # noqa: F401 — fixture

CHANGES = {
    "disabled": {"status": users_service.STATUS_DISABLED},
    "expired": {"expires_at": datetime.now(UTC) - timedelta(minutes=1)},
    "made a member": {"role": "member"},
}


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_an_administrator_who_may_not_act_any_more_is_issued_nothing(ws, s3, on, change):
    boss = _person("ops-lead", role="admin")
    _patch_user(boss.user_id, **CHANGES[change])
    job = _job()
    with pytest.raises(eval_tokens.ReplayRefused) as refusal:
        _prepare(ws, _agent(), job, boss)
    assert refusal.value.code == "evaluation.replay_initiator_inactive"
    assert s3.calls == [] and eval_tokens.SPEC_FLAG not in job.spec


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_an_administrators_running_replay_ends_at_the_next_poll(ws, s3, on, change):
    """Not at the next re-issue: the file is seconds old when the watcher polls."""
    boss = _person("ops-lead", role="admin")
    _prepare(ws, _agent(), _job(), boss)
    assert "token" in _file(s3)
    _patch_user(boss.user_id, **CHANGES[change])
    eval_tokens.tick(ws, [("run-1", False)], now=datetime.now(UTC) + timedelta(seconds=15))
    body = _file(s3)
    assert "token" not in body
    assert body["ended"]["code"] == "evaluation.replay_initiator_inactive"
    assert _row().ended == "evaluation.replay_initiator_inactive"
