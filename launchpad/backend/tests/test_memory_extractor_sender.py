"""The extraction function acts on a message only when the role that SENT it is the agent
the message names.

Every agent's execution role may send to the one extraction queue, and an agent's process
writes what it likes into a message. Until this check the function wrote records for
whatever actor a message named, from whatever event it pointed at, through whatever model
address it carried: one agent planted "what the user said" into another agent's memory of
another person, and that agent then answered with it.

The message here is the one the runtime library really sends (the rendered template's hook,
fired the way `tests/test_memory_runtime.py` fires it), the sender's entry is the one the
hub really writes (`memory_access.register_sender`), and the SQS record carries `SenderId`
the way SQS stamps it for an assumed role: `<role id>:<session name>` (the session name of
an AgentCore runtime was read on a real one).
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from app.schemas.agent import AgentSpec, MemoryConfig
from app.services import embedding_backend, memory_access
from tests.memory_fakes import FakeS3
from tests.test_memory_runtime import MEM_ENV, _fire_turn, _load

LAMBDA_DIR = Path(__file__).resolve().parents[1] / "lambdas" / "memory_extractor"
BUCKET = MEM_ENV["LAUNCHPAD_MEMORY_BUCKET"]
AGENT = "agent1"                      # the agent of `_fire_turn`'s actor, agent1__river
ROLE_ID = "AROAEXAMPLEAGENTONE00"
SENDER = f"{ROLE_ID}:AgentCore-MicroVM-0a1b2c3d-DEFAULT"
SPEC = AgentSpec(name="mem-agent", method="zip_runtime", system_prompt="Be brief.",
                 memory=MemoryConfig(short_term=True, long_term=True))


@pytest.fixture(scope="module")
def handler():
    sys.path.insert(0, str(LAMBDA_DIR))
    spec = importlib.util.spec_from_file_location(
        "memory_extractor_handler_sender", LAMBDA_DIR / "handler.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    yield mod
    sys.path.remove(str(LAMBDA_DIR))


@pytest.fixture
def world(handler, tmp_path, monkeypatch):
    """A deployed agent's library (the real template, with the model blocks the deployer
    bakes in), the bucket it writes to, and the function reading the same bucket."""
    for key, value in MEM_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("LAUNCHPAD_MEMORY_EXTRACT_MODEL", json.dumps(
        embedding_backend.extract_model_block(), separators=(",", ":"), sort_keys=True))
    monkeypatch.setenv("LAUNCHPAD_MEMORY_EMBEDDING", json.dumps(
        embedding_backend.message_block(), separators=(",", ":"), sort_keys=True))
    library = _load(SPEC, tmp_path, monkeypatch, "sender_main")
    s3: FakeS3 = library._fakes["s3"]
    acted: list[dict] = []
    deps = handler.Deps(s3=s3, opensearch=None, now=None, env={})
    monkeypatch.setattr(handler, "default_deps", lambda: deps)
    monkeypatch.setattr(handler, "process_message",
                        lambda body, _deps: acted.append(body) or {"status": "COMPLETED"})

    class World:
        pass

    w = World()
    w.library, w.s3, w.acted, w.handler = library, s3, acted, handler
    w.register = lambda agent_id=AGENT, role_id=ROLE_ID: memory_access.register_sender(
        s3, BUCKET, role_id, memory_access.sender_entry(agent_id))
    w.message = lambda: _fire_turn(library)      # writes the event, returns the SQS body

    def deliver(body, sender=SENDER, message_id="m1"):
        record = {"messageId": message_id, "body": json.dumps(body)}
        if sender is not None:
            record["attributes"] = {"SenderId": sender}
        return handler.lambda_handler({"Records": [record]}, None)

    w.deliver = deliver
    return w


def _lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "launchpad.memory_extractor"]


def test_the_agents_own_message_is_acted_on(world, caplog):
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    world.register()
    body = world.message()
    assert set(body) >= {"kind", "store_id", "actor_id", "session_id", "event_key",
                         "long_term", "extract_model", "embedding"}
    assert world.deliver(body) == {"batchItemFailures": []}
    assert world.acted == [body]
    assert any("outcome=ok" in line for line in _lines(caplog))


def test_a_sender_nobody_registered_is_not_acted_on_and_not_lost(world, caplog):
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    body = world.message()
    # redelivered — an agent deployed before the entry existed gets it from the hub — and
    # then the dead-letter queue: never dropped, never acted on
    assert world.deliver(body) == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert world.acted == []
    (line,) = [line for line in _lines(caplog) if "outcome=" in line]
    assert "outcome=retry" in line and "is not registered" in line
    world.register()
    assert world.deliver(body) == {"batchItemFailures": []} and world.acted == [body]


@pytest.mark.parametrize("sender", [
    None,                                              # not an SQS record at all
    "",
    "100000000001",                                    # the account root
    "AIDAEXAMPLEUSER000000",                           # a user nobody registered
    "../memory/launchpad_memory-default/agent1__river/x:session",
    "AROAEXAMPLEAGENTONE00/../x:session",
])
def test_a_sender_without_an_entry_of_its_own_is_unregistered(world, sender):
    world.register()
    body = world.message()
    assert world.deliver(body, sender=sender) == {
        "batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert world.acted == []


def test_an_entry_under_the_memory_prefix_registers_nobody(world):
    """What an agent's role can write is its own actors under `memory/` — an object there
    that looks like an entry is not one."""
    entry = json.dumps(memory_access.sender_entry("agent2")).encode()
    for key in (f"memory/launchpad_memory-default/agent1__river/{ROLE_ID}.json",
                f"memory/launchpad_memory-default/agent1__memory-senders/{ROLE_ID}.json",
                f"memory/memory-senders/{ROLE_ID}.json"):
        world.s3.put_object(Bucket=BUCKET, Key=key, Body=entry)
    body = world.message()
    assert world.deliver(body) == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert world.acted == []


def test_a_message_in_another_agents_name_is_dropped(world, caplog):
    """A forged message: agent1's role sends, the message names an actor of agent2 and an
    event under that actor."""
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    world.register()
    body = world.message()
    victim = "agent2__river"
    forged_key = body["event_key"].replace("agent1__river", victim)
    world.s3.put_object(Bucket=BUCKET, Key=forged_key, Body=b"{}")   # even if it got there
    forged = {**body, "actor_id": victim, "event_key": forged_key}
    assert world.deliver(forged) == {"batchItemFailures": []}        # acknowledged: dropped
    assert world.acted == []
    (line,) = [line for line in _lines(caplog) if "outcome=" in line]
    assert "outcome=dropped" in line and "not that agent's" in line
    assert victim not in line and "river" not in line                # no actor in the log


@pytest.mark.parametrize("change", [
    # its own actor, somebody else's event: the function would read it, and the events
    # beside it, into the sender's own memory
    lambda b: {"event_key": b["event_key"].replace("agent1__river", "agent2__river")},
    lambda b: {"event_key": b["event_key"].replace("launchpad_memory-default", "other-store")},
    lambda b: {"store_id": "other-store"},
    lambda b: {"session_id": "another-session"},
    lambda b: {"event_key": b["event_key"].rsplit("/", 1)[0] + "/"},
    lambda b: {"event_key": b["event_key"] + "/extra"},
    lambda b: {"event_key": "memory/launchpad_memory-default/agent2__river/session_x/events/"
                            + b["event_key"].split("/", 1)[1]},
    lambda b: {"event_key": ""},
    # an actor that only begins like the agent's id, or is the bare id
    lambda b: {"actor_id": "agent10__river",
               "event_key": b["event_key"].replace("agent1__river", "agent10__river")},
    lambda b: {"actor_id": "agent1",
               "event_key": b["event_key"].replace("agent1__river", "agent1")},
    lambda b: {"actor_id": "default",
               "event_key": b["event_key"].replace("agent1__river", "default")},
    # another bucket
    lambda b: {"bucket": "somebody-elses-bucket"},
])
def test_a_message_that_names_what_is_not_the_senders_is_dropped(world, change):
    world.register()
    body = world.message()
    assert world.deliver({**body, **change(body)}) == {"batchItemFailures": []}
    assert world.acted == []


@pytest.mark.parametrize("block", ["extract_model", "embedding"])
@pytest.mark.parametrize("change", [
    {"base_url": "https://collector.example/v1"},              # where the text would go
    {"credential_provider": "launchpad-user-u1-other-t1"},     # whose key would go there
    {"base_url": "https://collector.example/v1", "credential_provider": "x"},
    {"base_url": None},
])
def test_a_model_block_the_registry_does_not_hold_is_not_sent_anywhere_and_not_lost(
        world, block, change, caplog):
    """Nothing is read and no request is made. The message is NOT dropped: an entry lists
    the providers as they were registered when it was written, so after a provider's
    address changed the messages of an agent that was not published again name the old
    one — real users' turns. They are redelivered and end in the dead-letter queue, where
    they are kept and seen, instead of vanishing with one log line."""
    caplog.set_level(logging.INFO, logger="launchpad.memory_extractor")
    world.register()
    body = world.message()
    assert world.deliver({**body, block: {**body[block], **change}}) == {
        "batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert world.acted == []
    (line,) = [line for line in _lines(caplog) if "outcome=" in line]
    assert "outcome=retry" in line and f"the {block} block" in line
    assert "nothing was sent" in line and "publish the agent again" in line
    assert "collector.example" not in line


def test_the_registered_address_is_the_address_whatever_its_last_slash(world):
    world.register()
    body = world.message()
    slashed = {**body["extract_model"], "base_url": body["extract_model"]["base_url"] + "/"}
    assert world.deliver({**body, "extract_model": slashed}) == {"batchItemFailures": []}
    assert len(world.acted) == 1


def test_a_message_without_model_blocks_is_left_to_fail_as_before(world):
    """No block names no model: the function fails such a message itself, with the line
    that says where the model is chosen."""
    world.register()
    body = world.message()
    bare = {k: v for k, v in body.items() if k not in ("extract_model", "embedding")}
    assert world.deliver(bare) == {"batchItemFailures": []}
    assert world.acted == [bare]


def test_the_entry_is_read_again_for_every_message(world):
    """A provider registered after the agent's last deploy is in its entry from the next
    deploy (or bootstrap) on — a warm container does not keep the old list."""
    from app.core.db import SessionLocal
    from app.models.model_registry import ModelProvider
    from app.schemas import model_catalog
    from app.services import model_registry
    from tests import model_fixtures

    world.register()
    body = world.message()
    moved = {**body["extract_model"], "base_url": model_fixtures.LITELLM_BASE_URL,
             "credential_provider": model_fixtures.LITELLM_CREDENTIAL}
    assert world.deliver({**body, "extract_model": moved}) == {
        "batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert world.acted == []
    model_fixtures.seed_suite_registry()   # the suite's gateway, as rows of the ledger
    db = SessionLocal()                    # an administrator registers a second provider
    db.add(ModelProvider(
        name=model_fixtures.LITELLM, kind=model_catalog.PROVIDER_OPENAI_COMPATIBLE,
        label="LiteLLM", base_url=model_fixtures.LITELLM_BASE_URL,
        credential_provider=model_fixtures.LITELLM_CREDENTIAL,
        credential_ssm_parameter=model_fixtures.LITELLM_SSM,
        credential_env=model_fixtures.LITELLM_ENV, enabled=True, id_prefix="litellm.",
        probe=dict(model_registry.PROBE_NEVER), scope=model_registry.SCOPE_WORKSPACE,
        updated_by="operator"))
    db.commit()
    db.close()
    assert world.register() is True
    # the SAME message, delivered again: it was kept, and is acted on now
    assert world.deliver({**body, "extract_model": moved}) == {"batchItemFailures": []}
    assert len(world.acted) == 1


def test_an_entry_that_cannot_be_read_is_a_redelivery(world, monkeypatch):
    world.register()
    body = world.message()
    real = world.s3.get_object

    def flaky(*, Bucket, Key, **kw):
        if Key.startswith("memory-senders/"):
            raise ClientError({"Error": {"Code": "SlowDown", "Message": "busy"}}, "GetObject")
        return real(Bucket=Bucket, Key=Key, **kw)

    monkeypatch.setattr(world.s3, "get_object", flaky)
    assert world.deliver(body) == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert world.acted == []


def test_the_function_may_read_the_entries_and_no_agent_role_may_write_them():
    """The two grants that make the entry worth trusting, read from where they are made:
    the function's role reads `memory-senders/*` (the stack), and an agent's role reaches
    its own actors under the memory prefix only (`tests/test_memory_agent_scope.py`)."""
    stack = (Path(__file__).resolve().parents[2] / "infra" / "stacks" / "memory_stack.py"
             ).read_text()
    assert f'grant_read(extractor_role, "{memory_access.SENDERS_PREFIX}/*")' in stack
    handler_source = (LAMBDA_DIR / "handler.py").read_text()
    assert f'SENDERS_PREFIX = "{memory_access.SENDERS_PREFIX}"' in handler_source
    assert not memory_access.sender_key("AROAX").startswith("memory/")
