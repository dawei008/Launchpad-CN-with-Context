"""Refreshing the tool list of an MCP record a gateway import already created.

The service behind a gateway target can gain a tool after its record was imported. A
repeated import leaves an existing record's content alone and
``POST /records/{id}/reimport`` is for git / url skills (400 ``registry.not_reimportable``);
deleting the record is no way out, because agents hold it by id.

``POST /api/registry/import-gateway`` with ``refresh: true`` brings the record up to date,
and it keeps the review rules of the import:

* it is an administrator's (403 ``registry.refresh_admin_only`` for a member, nothing read
  or written) — these records have no creator, and a record without one is an
  administrator's to change;
* only the import's own record is rewritten, never a record somebody authored under the
  target's name, and never one an administrator rejected or disabled;
* new content re-enters review like every content write (``update_record`` → DRAFT, the
  version bumped) and is then settled exactly as a NEW record of that gateway would be:
  the platform gateway's is approved by ``system``, another gateway's is submitted and
  waits for an administrator;
* a tool list that could not be read is never written over one that was.

Real ``LocalRegistryBackend`` on the hermetic ledger; the control plane and the gateway's
``tools/list`` are stubbed — no AWS.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from app.services import mcp_client, registry_console
from app.services import registry_backend as reg
from app.services.registry_local import LocalRegistryBackend
from tests import test_visibility as tv
from tests.conftest import adopt_gateway, set_default_resources
from tests.test_registry_import_gateway import (
    OTHER,
    PLATFORM,
    PLATFORM_URL,
    _control,
    _default_ws,
    _dynamic_target,
    _lambda_target,
)

app, admin, ada = tv.app, tv.admin, tv.ada

TARGET_ID = "tgt0000001"
SIX = ["query", "list_metrics", "describe_schema", "rag_retrieval", "translate_sparql",
       "graph_traversal"]
SEVENTH = "list_data_domains"
SAMPLE_SKILL = {
    "skill_md": "---\nname: expense-report-writer\n---\n",
    "definition": {"name": "expense-report-writer", "description": "", "version": "1.0.0",
                   "path": "s3://bkt/skills/expense-report-writer/", "files": []},
}


def _tool(name: str, description: str | None = None) -> dict[str, Any]:
    return {"name": f"orders-api___{name}", "description": description or f"{name} desc",
            "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}}}


@pytest.fixture
def world(monkeypatch, admin):
    """The platform gateway with one MCP-server target (only the live ``tools/list`` knows
    its tools — the shape of the data service's target) and an adopted second gateway."""
    backend = LocalRegistryBackend()
    reg.set_backend(backend)
    set_default_resources({"gateway_url": PLATFORM_URL, "gateway_id": "gw-1",
                           "artifacts_bucket": "bkt"})
    targets = {"gw-1": [_dynamic_target(TARGET_ID, "orders-api")],
               "gw-2": [_lambda_target("tgt0000003", "crm", ["lookup_account"])]}
    control = _control([OTHER, PLATFORM], targets)
    adopt_gateway("gw-2")
    monkeypatch.setattr(registry_console, "control_client", lambda _ws: control)
    live: dict[str, Any] = {"tools": [_tool(name) for name in SIX], "error": None}

    def tools_list(_ws):
        if live["error"] is not None:
            raise live["error"]
        return list(live["tools"])

    monkeypatch.setattr(mcp_client, "tools_list", tools_list)
    monkeypatch.setattr(registry_console, "upload_skill_bundle", lambda _ws: SAMPLE_SKILL)
    yield {"backend": backend, "live": live, "targets": targets, "control": control}
    reg.set_backend(None)


def _import(client, **body: Any):
    return client.post("/api/registry/import-gateway", json={"target_ids": [TARGET_ID], **body})


def _item(response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    return response.json()["results"][0]


def _record(world, record_id: str) -> dict[str, Any]:
    return world["backend"].get_record(_default_ws(), record_id)


def _tool_names(record: dict[str, Any]) -> list[str]:
    return [t["name"] for t in
            json.loads(record["descriptors"]["mcp"]["tools"]["inlineContent"])["tools"]]


def _six_tool_record(world, admin) -> dict[str, Any]:
    """The record as the first import left it, then the service gains its seventh tool."""
    item = _item(_import(admin))
    assert item["created"] is True and item["status"] == "APPROVED"
    world["live"]["tools"].append(_tool(SEVENTH))
    return _record(world, item["record_id"])


# ---------- a target gains a tool ----------


def test_a_repeated_import_leaves_the_record_as_it_was(world, admin):
    """Without ``refresh`` an existing record is not rewritten."""
    before = _six_tool_record(world, admin)
    item = _item(_import(admin))
    assert item["created"] is False and item.get("refreshed") is not True
    assert _record(world, before["recordId"]) == before
    # … and the record's own reimport is not the way either (git / url skills only)
    res = admin.post(f"/api/registry/records/{before['recordId']}/reimport")
    assert res.status_code == 400 and res.json()["code"] == "registry.not_reimportable"


def test_an_administrators_refresh_brings_the_record_to_what_the_gateway_lists(world, admin):
    before = _six_tool_record(world, admin)
    assert len(_tool_names(before)) == 6

    body = _import(admin, refresh=True).json()
    item = body["results"][0]
    assert item["record_id"] == before["recordId"]  # the same record: agents hold it by id
    assert item["created"] is False and item["refreshed"] is True and "error" not in item
    assert item["status"] == "APPROVED"

    after = _record(world, before["recordId"])
    assert _tool_names(after) == [f"orders-api___{name}" for name in [*SIX, SEVENTH]]
    assert after["descriptors"]["mcp"]["gateway"]["runtime_tools"] == _tool_names(after)
    assert "7 MCP tool(s)" in after["description"]
    # it went through review again, as a content write does, and was decided as a new
    # record of the platform gateway is: by `system`, with the platform's reason
    assert after["recordVersion"] == reg.bump_minor_version(before["recordVersion"])
    assert after["status"] == "APPROVED"
    assert after["decidedBy"] == registry_console.PLATFORM_TARGET_ACTOR
    assert after["statusReason"] == registry_console.PLATFORM_TARGET_REASON
    assert after["createdBy"] is None and after["createdByName"] is None
    assert registry_console._mcp_record_url(after) == PLATFORM_URL

    # what the create wizard offers follows
    servers = admin.get("/api/registry/attachables?refresh=true").json()["mcp_servers"]
    offered = next(s for s in servers if s["record_id"] == before["recordId"])
    assert f"orders-api___{SEVENTH}" in offered["runtime_tools"]


def test_a_changed_definition_is_refreshed_too(world, admin):
    before = _six_tool_record(world, admin)
    world["live"]["tools"][1] = _tool("list_metrics", "changed")
    item = _item(_import(admin, refresh=True))
    assert item["refreshed"] is True
    listed = json.loads(_record(world, before["recordId"])["descriptors"]["mcp"]["tools"]
                        ["inlineContent"])["tools"]
    assert listed == world["live"]["tools"]


def test_a_refresh_that_finds_nothing_to_change_writes_nothing(world, admin):
    before = _six_tool_record(world, admin)
    assert _item(_import(admin, refresh=True))["refreshed"] is True
    settled = _record(world, before["recordId"])
    again = _item(_import(admin, refresh=True))
    assert again["refreshed"] is False and again["status"] == "APPROVED"
    assert _record(world, before["recordId"]) == settled  # same version, same instant


def test_an_agent_that_holds_the_record_is_not_touched(world, admin):
    """An agent names the record by id and keeps its own list of the tools it mounted; a
    publish resolves the id to the gateway through the record's URL."""
    from app.core.db import SessionLocal
    from app.models.ledger import Agent

    before = _six_tool_record(world, admin)
    spec = {"name": "holder", "tools": [{"type": "gateway", "name": "orders-api", "config": {
        "record_id": before["recordId"], "gateway_id": "gw-1", "tools": _tool_names(before)}}]}
    agent_id = tv._add(Agent(name="holder", method="zip_runtime", status="active", spec=spec))

    assert _item(_import(admin, refresh=True))["refreshed"] is True
    db = SessionLocal()
    try:
        row = db.get(Agent, agent_id)
        assert row.spec == spec and row.status == "active"
    finally:
        db.close()
    after = _record(world, before["recordId"])
    assert after["recordId"] == before["recordId"] and after["createdAt"] == before["createdAt"]
    assert registry_console._mcp_record_url(after) == registry_console._mcp_record_url(before)


# ---------- the review rules ----------


def test_a_member_cannot_refresh(world, admin, ada):
    """A member may add a target to the platform gateway (``identity.manage``), so a
    member's request must neither publish what the gateway lists now nor take an approved
    record out of the catalog."""
    _ada_id, ada_client = ada
    before = _six_tool_record(world, admin)
    res = _import(ada_client, refresh=True)
    assert res.status_code == 403 and res.json()["code"] == "registry.refresh_admin_only"
    assert _record(world, before["recordId"]) == before
    # the member's ordinary import rewrites nothing and approves nothing
    item = _item(_import(ada_client))
    assert item["created"] is False and item.get("refreshed") is not True
    assert _record(world, before["recordId"]) == before


def test_a_members_refresh_is_refused_before_anything_is_read(world, admin, ada):
    _ada_id, ada_client = ada
    for body in ({"gateway_id": "gw-none", "refresh": True},
                 {"target_ids": ["nope"], "refresh": True}):
        res = ada_client.post("/api/registry/import-gateway", json=body)
        assert res.status_code == 403 and res.json()["code"] == "registry.refresh_admin_only"
    assert world["control"].get_gateway.call_count == 0
    assert world["control"].list_gateway_targets.call_count == 0


def test_a_record_somebody_authored_under_the_targets_name_is_never_rewritten(
    world, admin, ada
):
    from app.models.ledger import RegistryRecord

    ada_id, _client = ada
    rid = tv._add(RegistryRecord(
        record_type="MCP", name="orders-api", description="member text",
        record_version="1.0.0-mcp", status="APPROVED", created_by=ada_id, created_by_name="ada",
        descriptors=reg.build_mcp_descriptors(
            target="orders-api", description="member text", gateway_url=PLATFORM_URL,
            tools=None),
    ))
    before = _record(world, rid)
    item = _item(_import(admin, refresh=True))
    assert item["error_code"] == registry_console.NAME_HELD_CODE
    assert item.get("refreshed") is not True
    assert _record(world, rid) == before


@pytest.mark.parametrize("action", ["reject", "disable"])
def test_a_decision_an_administrator_took_is_not_undone(world, admin, action):
    """REJECTED and DEPRECATED are decisions: a refresh approves nothing over them."""
    first = _item(_import(admin))
    rid = first["record_id"]
    if action == "reject":
        # APPROVED → REJECTED is not a transition: put the record back into review first
        ws = _default_ws()
        world["backend"].update_record(
            ws, rid, record_version="1.1.0-mcp",
            descriptors=_record(world, rid)["descriptors"])
        world["backend"].submit_record(ws, rid)
    version = admin.get(f"/api/registry/records/{rid}").json()["version"]
    res = admin.post(f"/api/registry/records/{rid}/action",
                     json={"action": action, "version": version})
    assert res.status_code == 200, res.text
    world["live"]["tools"].append(_tool(SEVENTH))
    before = _record(world, rid)
    assert before["status"] in ("REJECTED", "DEPRECATED")

    item = _item(_import(admin, refresh=True))
    assert item["error_code"] == registry_console.NOT_REFRESHABLE_CODE
    assert item["refreshed"] is False and item["status"] == before["status"]
    assert _record(world, rid) == before


def test_a_list_that_could_not_be_read_is_not_written_over_one_that_was(world, admin):
    before = _six_tool_record(world, admin)
    world["live"]["error"] = RuntimeError("gateway is mid-rollout")
    item = _item(_import(admin, refresh=True))
    assert item["error_code"] == registry_console.REFRESH_UNAVAILABLE_CODE
    assert item["refreshed"] is False
    assert _record(world, before["recordId"]) == before

    # the gateway answers, but does not list this target (not synchronized yet)
    world["live"]["error"] = None
    world["live"]["tools"] = [{"name": "weather___now", "description": "", "inputSchema": {}}]
    item = _item(_import(admin, refresh=True))
    assert item["error_code"] == registry_console.REFRESH_UNAVAILABLE_CODE
    assert _record(world, before["recordId"]) == before


def test_a_record_still_in_review_is_refreshed_and_settled_like_the_import_settles_it(
    world, admin, ada
):
    """A member's import only submitted the record; the administrator's refresh rewrites
    it and approves it — what the administrator's plain import would have done to it."""
    _ada_id, ada_client = ada
    submitted = _item(_import(ada_client))
    assert submitted["created"] is True and submitted["status"] == "PENDING_APPROVAL"
    world["live"]["tools"].append(_tool(SEVENTH))
    item = _item(_import(admin, refresh=True))
    assert item["refreshed"] is True and item["status"] == "APPROVED"
    after = _record(world, submitted["record_id"])
    assert len(_tool_names(after)) == 7
    assert after["decidedBy"] == registry_console.PLATFORM_TARGET_ACTOR


def test_another_gateways_record_goes_back_to_an_administrators_review(world, admin):
    """Nothing of a gateway that is not the platform's is approved by `system`: its
    refreshed record is submitted, as its new record is, and an administrator decides on
    the version that was written."""
    first = admin.post("/api/registry/import-gateway", json={"gateway_id": "gw-2"})
    rid = _item(first)["record_id"]
    version = admin.get(f"/api/registry/records/{rid}").json()["version"]
    approved = admin.post(f"/api/registry/records/{rid}/action",
                          json={"action": "approve", "version": version})
    assert approved.json()["status"] == "APPROVED"
    world["targets"]["gw-2"][0] = _lambda_target("tgt0000003", "crm",
                                                 ["lookup_account", "open_ticket"])

    item = _item(admin.post("/api/registry/import-gateway",
                            json={"gateway_id": "gw-2", "refresh": True}))
    assert item["refreshed"] is True and item["status"] == "PENDING_APPROVAL"
    after = _record(world, rid)
    assert _tool_names(after) == ["crm___lookup_account", "crm___open_ticket"]
    assert after["status"] == "PENDING_APPROVAL" and after["decidedBy"] is None
    assert after["recordVersion"] == reg.bump_minor_version(version)
    servers = admin.get("/api/registry/attachables?refresh=true").json()["mcp_servers"]
    assert rid not in [s["record_id"] for s in servers]  # not offered until approved
    # an approval that names the version read BEFORE the refresh does not land on it
    stale = admin.post(f"/api/registry/records/{rid}/action",
                       json={"action": "approve", "version": version})
    assert stale.status_code == 409 and stale.json()["code"] == "registry.record_changed"


def test_host_side_triggers_do_not_refresh(world, admin):
    """Bootstrap and ``sync-defaults`` keep their contract: existing records are left
    alone, content included — the refresh is asked for, by name, on the import."""
    before = _six_tool_record(world, admin)
    registry_console.ensure_default_records(_default_ws(), auto_approve=True)
    after = _record(world, before["recordId"])
    assert after == before


# ---------- the rest of the refresh's rules ----------


def test_a_name_taken_between_the_two_reads_is_held_not_adopted(world, admin, ada, monkeypatch):
    """The import looks the name up, then upserts. A member's registration that lands in
    between is the record the upsert answers — it must be judged itself, like the
    reconcile judges its row: never rewritten to the gateway's URL and approved."""
    from app.services import creators

    ada_id, _client = ada
    backend = world["backend"]
    real_upsert = backend.upsert_record
    seen: dict[str, Any] = {}

    def upsert(workspace, **kw):
        if kw["name"] == "orders-api" and not seen:
            seen["entered"] = True
            token = reg.current_creator.set(creators.Creator(user_id=ada_id, name="ada"))
            try:
                seen["record"] = registry_console.register_mcp_server(
                    workspace, "orders-api", "member text", "https://mcp.example.test/mcp")
            finally:
                reg.current_creator.reset(token)
        return real_upsert(workspace, **kw)

    monkeypatch.setattr(backend, "upsert_record", upsert)
    item = _item(_import(admin, refresh=True))
    assert item["error_code"] == registry_console.NAME_HELD_CODE
    assert item.get("refreshed") is not True and item["held_by"]["origin"] == "member"
    after = _record(world, seen["record"]["recordId"])
    assert after == seen["record"] and after["status"] == "DRAFT"
    assert after["createdBy"] == ada_id


def test_a_reject_that_lands_between_the_steps_of_a_refresh_stays(world, admin, monkeypatch):
    """A reject does not bump the version, so naming the version is not enough: every
    step is conditional on the record as the step before left it."""
    before = _six_tool_record(world, admin)
    backend = world["backend"]
    real_set = backend.set_record_status
    rejected: dict[str, Any] = {}

    def set_status(workspace, record_id, status, reason, **kw):
        out = real_set(workspace, record_id, status, reason, **kw)
        if status == "PENDING_APPROVAL" and not rejected:
            token = reg.current_actor.set("an-administrator")
            try:
                rejected["record"] = backend.reject_record(
                    workspace, record_id, expected_version=out["recordVersion"])
            finally:
                reg.current_actor.reset(token)
        return out

    monkeypatch.setattr(backend, "set_record_status", set_status)
    item = _item(_import(admin, refresh=True))
    assert item["error_code"] == "registry.record_changed" and item["refreshed"] is False
    assert item["status"] == "REJECTED"
    after = _record(world, before["recordId"])
    assert after["status"] == "REJECTED" and after["decidedBy"] == "an-administrator"


def test_one_targets_conflict_is_its_own_failure_item(world, admin, monkeypatch):
    """A write that overtook one record's refresh fails that item; the other targets of
    the request are refreshed and the catalog the wizard reads is not served stale."""
    from app.services.registry_local import RegistryConflictError

    world["targets"]["gw-1"].append(_lambda_target("tgt0000002", "weather", ["forecast"]))
    forecast = {"name": "weather___forecast", "description": "f", "inputSchema": {}}
    world["live"]["tools"].append(forecast)
    both = {"target_ids": [TARGET_ID, "tgt0000002"]}
    first = admin.post("/api/registry/import-gateway", json=both).json()["results"]
    ids = {r["name"]: r["record_id"] for r in first}
    world["live"]["tools"] += [_tool(SEVENTH), {**forecast, "name": "weather___hourly"}]
    admin.get("/api/registry/attachables")  # the 60 s cache now holds the old lists

    backend = world["backend"]
    real_update = backend.update_record

    def update(workspace, record_id, **kw):
        if record_id == ids["weather"]:
            raise RegistryConflictError("registry.record_changed", "overtaken",
                                        record_id=record_id)
        return real_update(workspace, record_id, **kw)

    monkeypatch.setattr(backend, "update_record", update)
    res = admin.post("/api/registry/import-gateway", json={**both, "refresh": True})
    assert res.status_code == 200, res.text
    by_name = {r["name"]: r for r in res.json()["results"]}
    assert by_name["orders-api"]["refreshed"] is True and "error" not in by_name["orders-api"]
    assert by_name["weather"]["error_code"] == "registry.record_changed"
    assert by_name["weather"]["refreshed"] is False and by_name["weather"]["status"] == "APPROVED"
    servers = admin.get("/api/registry/attachables").json()["mcp_servers"]
    offered = next(s for s in servers if s["record_id"] == ids["orders-api"])
    assert f"orders-api___{SEVENTH}" in offered["runtime_tools"]


def test_another_gateways_record_left_in_draft_is_submitted_by_the_next_refresh(world, admin):
    """A refresh that was interrupted after its content write leaves the record in DRAFT
    with the right content; the re-run must not answer "nothing to do" and leave it out
    of review."""
    rid = _item(admin.post("/api/registry/import-gateway", json={"gateway_id": "gw-2"}))[
        "record_id"]
    ws = _default_ws()
    current = _record(world, rid)
    world["backend"].update_record(ws, rid, descriptors=current["descriptors"],
                                   record_version="1.1.0-mcp")
    assert _record(world, rid)["status"] == "DRAFT"
    item = _item(admin.post("/api/registry/import-gateway",
                            json={"gateway_id": "gw-2", "refresh": True}))
    assert item["refreshed"] is False and "error" not in item
    assert item["status"] == "PENDING_APPROVAL"
    assert _record(world, rid)["decidedBy"] is None


def test_a_definition_that_differs_only_in_a_values_type_is_a_different_definition(
    world, admin
):
    def with_default(value: Any) -> dict[str, Any]:
        tool = _tool("query")
        tool["inputSchema"] = {"type": "object", "properties": {
            "limit": {"default": value, "enum": [value]}}}
        return tool

    world["live"]["tools"][0] = with_default("10")
    rid = _item(_import(admin))["record_id"]
    world["live"]["tools"][0] = with_default(10)
    item = _item(_import(admin, refresh=True))
    assert item["refreshed"] is True
    listed = json.loads(_record(world, rid)["descriptors"]["mcp"]["tools"]["inlineContent"])
    assert listed["tools"] == world["live"]["tools"]


def test_a_record_that_lists_the_same_tools_is_not_sent_through_review_again(world, admin):
    """Neither an administrator's description edit nor the missing ``gateway`` block of a
    record the defaults sync made is a changed tool list."""
    # another gateway's approved record, its description edited by an administrator
    rid = _item(admin.post("/api/registry/import-gateway", json={"gateway_id": "gw-2"}))[
        "record_id"]
    version = admin.get(f"/api/registry/records/{rid}").json()["version"]
    admin.post(f"/api/registry/records/{rid}/action",
               json={"action": "approve", "version": version})
    assert admin.put(f"/api/registry/records/{rid}",
                     json={"description": "our CRM"}).status_code == 200
    edited = _record(world, rid)
    assert edited["status"] == "APPROVED"
    item = _item(admin.post("/api/registry/import-gateway",
                            json={"gateway_id": "gw-2", "refresh": True}))
    assert item["refreshed"] is False and item["status"] == "APPROVED"
    assert _record(world, rid) == edited

    # the platform gateway's record as bootstrap / sync-defaults writes it: no gateway block
    made = next(r for r in registry_console.ensure_default_records(
        _default_ws(), auto_approve=True) if r["name"] == "orders-api")
    synced = _record(world, made["record_id"])
    assert "gateway" not in synced["descriptors"]["mcp"]
    item = _item(_import(admin, refresh=True))
    assert item["refreshed"] is False and _record(world, made["record_id"]) == synced
    # … and when its tools do change it is rewritten, and gains the block
    world["live"]["tools"].append(_tool(SEVENTH))
    assert _item(_import(admin, refresh=True))["refreshed"] is True
    assert len(_record(world, made["record_id"])["descriptors"]["mcp"]["gateway"]
               ["runtime_tools"]) == 7


def test_the_order_the_gateway_lists_its_tools_in_is_not_a_change(world, admin):
    before = _six_tool_record(world, admin)
    assert _item(_import(admin, refresh=True))["refreshed"] is True
    settled = _record(world, before["recordId"])
    world["live"]["tools"].reverse()
    assert _item(_import(admin, refresh=True))["refreshed"] is False
    assert _record(world, before["recordId"]) == settled


def test_a_description_somebody_wrote_survives_a_refresh(world, admin):
    before = _six_tool_record(world, admin)
    rid = before["recordId"]
    assert admin.put(f"/api/registry/records/{rid}",
                     json={"description": "orders, by the data team"}).status_code == 200
    assert _item(_import(admin, refresh=True))["refreshed"] is True
    after = _record(world, rid)
    assert after["description"] == "orders, by the data team" and len(_tool_names(after)) == 7


def test_a_disabled_record_that_is_up_to_date_is_no_failure(world, admin):
    """A refusal says a rewrite that was needed could not be made — not that the record
    is in a state a refresh would not touch."""
    rid = _item(_import(admin))["record_id"]
    version = admin.get(f"/api/registry/records/{rid}").json()["version"]
    admin.post(f"/api/registry/records/{rid}/action",
               json={"action": "disable", "version": version})
    before = _record(world, rid)
    item = _item(_import(admin, refresh=True))
    assert "error" not in item and item["refreshed"] is False
    assert item["status"] == "DEPRECATED" and _record(world, rid) == before
