"""The operator's ledger command (`backend/scripts/feishu_channel.py`,
`docs/cn/interfaces/deploy.md` §16.5): register, set the organization, end, list, read the
record — and the channel key, answered once, into a pipe only."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from app.models.ledger import Channel
from tests.channels.conftest import (
    APP_ID,
    S1,
    TENANT,
    bound,
    channel,
    credentials,
    rows,
    signed_in,
)
from tests.coa_delegation.conftest import make_agent

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "feishu_channel.py"


@pytest.fixture
def command(capsys):
    spec = importlib.util.spec_from_file_location("feishu_channel_command", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(*argv: str) -> tuple[int, dict]:
        capsys.readouterr()
        code = module.main(list(argv))
        out = capsys.readouterr().out.strip()
        return code, json.loads(out) if out else {}

    return run


def test_register_answers_the_key_once_and_the_ledger_keeps_its_hash(app, command):
    agent = make_agent()
    code, answer = command("register", "--agent", agent.id, "--name", "数据助手", "--app-id",
                           APP_ID, "--emit-key")
    assert code == 0 and answer["key"].startswith("lpch_") and answer["agent_id"] == agent.id
    assert answer["tenant_key"] is None and answer["workspace_id"] == "default"
    (row,) = rows(Channel)
    assert row.id == answer["channel_id"] and answer["key"] not in str(vars(row))
    assert len(row.key_hash) == 64 and row.created_by == "operator"
    # nothing else ever answers it
    listed = command("list")[1]["channels"][0]
    assert not {"key", "key_hash"} & set(listed) and answer["key"] not in json.dumps(listed)
    # one active channel per chat application
    code, refused = command("register", "--agent", agent.id, "--name", "另一个", "--app-id",
                            APP_ID, "--emit-key")
    assert code == 1 and refused["error"] == "channel.app_in_use" and len(rows(Channel)) == 1


def test_register_refuses_to_answer_the_key_without_being_told_where_it_goes(app, command,
                                                                              capsys):
    agent = make_agent()
    code, answer = command("register", "--agent", agent.id, "--name", "n", "--app-id", APP_ID)
    assert code == 2 and answer == {} and rows(Channel) == []


def test_an_agent_that_is_not_there_registers_nothing(app, command):
    code, refused = command("register", "--agent", "nobody", "--name", "n", "--app-id", APP_ID,
                            "--emit-key")
    assert code == 1 and refused["error"] == "agent.not_found" and rows(Channel) == []


def test_the_organization_is_set_once(app, command):
    ch = channel(tenant=None)
    assert command("set-tenant", "--channel", ch["id"], "--tenant-key", TENANT) == (
        0, {"channel_id": ch["id"], "tenant_key": TENANT})
    code, refused = command("set-tenant", "--channel", ch["id"], "--tenant-key", "another")
    assert code == 1 and refused["error"] == "channel.tenant_set"
    assert command("list")[1]["channels"][0]["tenant_key"] == TENANT


def test_the_record_and_the_end(browser, provider, admin, bot, command):
    signed_in(browser, provider, admin)
    ch = channel()
    got = bound(bot, browser, provider, ch)
    listed = command("list")[1]["channels"]
    assert [(c["id"], c["status"], c["bindings"]) for c in listed] == [(ch["id"], "active", 1)]
    code, record = command("bindings", "--account", "ada")
    assert code == 0 and [(e["event"], e["sender"], e["credential_id"])
                          for e in record["events"]] == [("bound", S1, got["credential_id"])]
    assert command("bindings", "--sender", "st0001")[1] == record      # by the end of the id
    assert command("bindings", "--account", "bob")[1] == {"events": []}
    assert command("end", "--channel", ch["id"]) == (
        0, {"channel_id": ch["id"], "ended_credentials": 1})
    assert credentials() == []
    events = command("bindings", "--channel", ch["id"])[1]["events"]
    assert [(e["event"], e["reason"]) for e in events] == [("ended", "channel_ended"),
                                                          ("bound", None)]
    code, refused = command("end", "--channel", "no-such-channel")
    assert code == 1 and refused["error"] == "channel.not_found"


def test_a_channel_is_not_ended_by_a_process_that_cannot_reach_the_identity_provider(
        browser, provider, admin, bot, command, monkeypatch, capsys):
    """Ending a channel hands its bindings' kept sign-ins to the revocation queue; a process
    without the provider's settings would forget them here and leave them good there."""
    from app.services import oidc

    signed_in(browser, provider, admin)
    ch = channel()
    bound(bot, browser, provider, ch)
    monkeypatch.setattr(oidc, "enabled", lambda _settings=None: False)
    code, answer = command("end", "--channel", ch["id"])
    assert code == 2 and answer == {} and len(credentials()) == 1
    monkeypatch.undo()
    assert command("end", "--channel", ch["id"])[0] == 0 and credentials() == []

