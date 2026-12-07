"""Routes that list what the cloud ACCOUNT holds are not a member's.

The platform shares its account with other environments and other tools, so a list of "what
is in the account" is a list of other people's resources. The gateways and the memories have
their own files (`test_environment_gateways.py`, `test_environment_memory_resources.py`);
these are the remaining routes that list the account:

* the evaluation wizard's log-source pickers — every log group of the account with its
  size, every service name seen in the account's spans. A log source is an administrator's
  to evaluate (`run.log_source_admin_only`), and so are its pickers;
* the browser demo's options — every custom browser and browser profile of the account.
  The platform records none of them as its own, so none can be told apart: listing them,
  and running a demo on one (which can SAVE into a profile), is an administrator's.
"""

from types import SimpleNamespace

import pytest

import app.evaluation.pipeline_routers as pipeline_routers
import app.routers.tools as tools_router
from app.services import observability as obs
from tests import accounts
from tests import test_visibility as tv
from tests.test_conversation_privacy import _person

app, admin = tv.app, tv.admin


@pytest.fixture
def world(monkeypatch, app, admin):
    _ida_id, ida = _person(app, "ida", permissions=accounts.BUILDER)
    _carol_id, carol = _person(app, "carol", role="admin")
    asked: list[str] = []

    def log_groups(_logs, pattern=None):
        asked.append("log-groups")
        return {"log_groups": [{"name": "/aws/another-environment/app", "created_at": None,
                                "retention_days": None, "stored_bytes": 1}],
                "truncated": False}

    def insights(queries, *_a, **_k):
        asked.append("log-services")
        return {key: [] for key in queries}

    monkeypatch.setattr(pipeline_routers.log_streams, "list_log_groups", log_groups)
    monkeypatch.setattr(obs, "run_insights_queries", insights)

    def listing(_ws, operation, _key):
        asked.append(operation)
        if operation == "list_browsers":
            return [{"browserId": "their_browser-AAAA", "name": "their-browser"}]
        return [{"profileId": "their_profile-BBBB", "name": "their-profile", "status": "READY"}]

    control = SimpleNamespace(
        get_browser=lambda browserId: {"status": "READY"},
        get_browser_profile=lambda profileId: asked.append("get_browser_profile") or {
            "status": "READY"})
    monkeypatch.setattr(tools_router, "_list_control_resources", listing)
    monkeypatch.setattr(tools_router, "control_client", lambda _ws: control)
    monkeypatch.setattr(pipeline_routers.WorkspaceContext, "client",
                        lambda self, name: object(), raising=False)
    return SimpleNamespace(ida=ida, carol=carol, admin=admin, asked=asked)


@pytest.mark.parametrize("path", ["/api/eval/log-groups", "/api/eval/log-services"])
def test_the_log_source_pickers_are_an_administrators(world, path):
    refused = world.ida.get(path)
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "auth.forbidden"
    assert "another-environment" not in refused.text and world.asked == []
    for client in (world.carol, world.admin):
        assert client.get(path).status_code == 200, path
    assert world.asked


def test_a_member_is_offered_no_browser_or_profile_of_the_account(world):
    response = world.ida.get("/api/demos/browser/options")
    assert response.status_code == 200, response.text
    assert response.json() == {"browsers": [], "profiles": []}
    assert world.asked == [], "the account was not listed for a member"
    for client in (world.carol, world.admin):
        body = client.get("/api/demos/browser/options").json()
        assert [b["identifier"] for b in body["browsers"]] == ["their_browser-AAAA"]
        assert [p["identifier"] for p in body["profiles"]] == ["their_profile-BBBB"]


@pytest.mark.parametrize("body", [
    {"profile_identifier": "their_profile-BBBB"},
    {"profile_identifier": "their_profile-BBBB", "save_profile": True},
    {"browser_identifier": "their_browser-AAAA"},
])
def test_a_member_cannot_run_the_demo_on_a_browser_or_profile_of_the_account(world, body):
    response = world.ida.post("/api/demos/browser", json={"url": "https://example.com", **body})
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "tools.browser_resource_admin_only"
    assert world.asked == [], "refused before the account was asked about it"
