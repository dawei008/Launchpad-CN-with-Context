"""The catalogue record a deploy registers for an agent is its agent's creator's
(otherwise the record detail reads 「创建者 —」 and the
member who built the agent can do nothing with its record).

The register stage runs in a job thread, outside any request, where nothing stamps a record
by itself — and a record of nobody's is an administrator's. The stage names the agent's
creator, and an A2A record without a creator is stamped at startup from the agent that owns it.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from app.core import db as db_module
from app.core.db import SessionLocal
from app.deployer.registration import register_agent_record
from app.models.ledger import Agent, RegistryRecord
from tests import test_visibility as tv
from tests.conftest import ws_ctx
from tests.test_agent_visibility import _agent

app, admin, ada, bob = tv.app, tv.admin, tv.ada, tv.bob


def _register(agent_id: str) -> str:
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        record_id = register_agent_record(agent, ws_ctx())["record_id"]
        agent.registry_record_id = record_id
        db.commit()
        return record_id
    finally:
        db.close()


def test_the_record_a_deploy_registers_is_the_agents_creators(admin, ada, bob):
    ada_id, ada_client = ada
    _bob_id, bob_client = bob
    record_id = _register(_agent("ada-agent", ada_id))
    shown = ada_client.get(f"/api/registry/records/{record_id}").json()
    assert shown["type"] == "A2A"
    assert shown["created_by"] == ada_id
    assert shown["created_by_name"] == "someone"  # the agent row's display name
    # the creator's, like any record they registered: another member may not remove it
    refused = bob_client.delete(f"/api/registry/records/{record_id}")
    assert refused.status_code == 403 and refused.json()["code"] == "registry.forbidden"
    assert ada_client.delete(f"/api/registry/records/{record_id}").status_code in (200, 204)


def test_a_record_of_an_agent_without_a_creator_stays_an_administrators(admin, ada):
    _ada_id, ada_client = ada
    record_id = _register(_agent("preset-like", None))
    shown = admin.get(f"/api/registry/records/{record_id}").json()
    assert shown["created_by"] is None and shown["created_by_name"] is None
    assert ada_client.delete(f"/api/registry/records/{record_id}").status_code == 403


def _record_row(name: str, record_type: str = "A2A", created_by: str | None = None) -> str:
    return tv._add(RegistryRecord(
        record_type=record_type, name=name, description="d", record_version="1.0.0-a2a",
        status="PENDING_APPROVAL", created_by=created_by,
        created_by_name="x" if created_by else None, descriptors={},
    ))


def _creator_of(record_id: str) -> tuple[str | None, str | None]:
    db = SessionLocal()
    try:
        row = db.get(RegistryRecord, record_id)
        return row.created_by, row.created_by_name
    finally:
        db.close()


def test_records_registered_before_the_rule_are_stamped_at_startup(admin, ada, bob):
    """The startup stamp: only what is positively an agent's own A2A record, and only where
    nobody is recorded yet."""
    ada_id, _ = ada
    bob_id, _ = bob
    mine = _record_row("ada-old-agent")
    tv._add(Agent(name="ada-old-agent", method="zip_runtime", status="active",
                  created_by=ada_id, created_by_name="ada", registry_record_id=mine,
                  spec={"name": "ada-old-agent", "method": "zip_runtime", "system_prompt": "p"}))
    nobodys = _record_row("no-creator-agent")
    tv._add(Agent(name="no-creator-agent", method="zip_runtime", status="active",
                  registry_record_id=nobodys,
                  spec={"name": "no-creator-agent", "method": "zip_runtime",
                        "system_prompt": "p"}))
    unowned = _record_row("no-agent-points-here")
    # a record somebody is already recorded for is not re-pointed at the agent's creator
    taken = _record_row("already-stamped", created_by=bob_id)
    tv._add(Agent(name="already-stamped", method="zip_runtime", status="active",
                  created_by=ada_id, created_by_name="ada", registry_record_id=taken,
                  spec={"name": "already-stamped", "method": "zip_runtime",
                        "system_prompt": "p"}))
    # an agent row that names a record of another kind (never written, but not assumed)
    skill = _record_row("a-skill", record_type="AGENT_SKILLS")
    tv._add(Agent(name="odd", method="zip_runtime", status="active", created_by=ada_id,
                  created_by_name="ada", registry_record_id=skill,
                  spec={"name": "odd", "method": "zip_runtime", "system_prompt": "p"}))

    db_module._migrate(db_module.engine)
    assert _creator_of(mine) == (ada_id, "ada")
    assert _creator_of(nobodys) == (None, None)
    assert _creator_of(unowned) == (None, None)
    assert _creator_of(taken) == (bob_id, "x")
    assert _creator_of(skill) == (None, None)
    db_module._migrate(db_module.engine)  # again: nothing moves
    assert _creator_of(mine) == (ada_id, "ada")


def test_the_startup_stamp_survives_a_ledger_older_than_the_columns():
    """A ledger whose table has no creator columns: the step names no column the
    table does not have (the columns are added earlier in the same migration)."""
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE agents (id VARCHAR(64) PRIMARY KEY, name VARCHAR(64))"))
        conn.execute(sa.text(
            "CREATE TABLE registry_records (id VARCHAR(64) PRIMARY KEY, name VARCHAR(64))"))
    db_module._migrate_a2a_record_creators(engine)  # no error, nothing to do


@pytest.mark.parametrize("missing", ["agents", "registry_records"])
def test_the_startup_stamp_survives_a_missing_table(missing):
    engine = sa.create_engine("sqlite://")
    other = "registry_records" if missing == "agents" else "agents"
    with engine.begin() as conn:
        conn.execute(sa.text(f"CREATE TABLE {other} (id VARCHAR(64) PRIMARY KEY)"))  # noqa: S608
    db_module._migrate_a2a_record_creators(engine)
