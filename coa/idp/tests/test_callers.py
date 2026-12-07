# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The two programs that call the user actions, run against the function itself.

Each of them builds its own request. Here their own code sends it to the real handler (over the fake
provider), so a change of the interface that one of them has not followed fails here, by the caller's name:

* ``coa/e2e-cn/lib/fixtures.py``: the user of an end-to-end run;
* ``integration/acceptance/lpcoa_acceptance/aws.py``: the member of an acceptance run.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from .test_handler import handler_module, secrets_manager  # noqa: F401 - fixtures

REPOSITORY = Path(__file__).resolve().parents[3]
DEPLOYMENT = "coa3-v3"
FUNCTION = f"{DEPLOYMENT}-idp-init"
SECRET_PREFIX = f"{DEPLOYMENT}-idp/users/"
RUN_ID = "20261130-101500"  # the shape both tools give a run that was not named


def _module(name: str, *path: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, REPOSITORY.joinpath(*path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _package(name: str, *path: str) -> None:
    directory = REPOSITORY.joinpath(*path)
    spec = importlib.util.spec_from_file_location(
        name, directory / "__init__.py", submodule_search_locations=[str(directory)]
    )
    assert spec is not None and spec.loader is not None
    sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sys.modules[name])


@pytest.fixture(scope="module")
def e2e_fixtures():
    _package("coa_e2e_cn_lib", "coa", "e2e-cn", "lib")
    yield importlib.import_module("coa_e2e_cn_lib.fixtures")
    for name in [n for n in sys.modules if n.split(".")[0] == "coa_e2e_cn_lib"]:
        del sys.modules[name]


@pytest.fixture(scope="module")
def acceptance_aws():
    yield _module("lpcoa_acceptance_aws_under_test", "integration", "acceptance", "lpcoa_acceptance", "aws.py")
    del sys.modules["lpcoa_acceptance_aws_under_test"]


class TheFunction:
    """A Lambda client whose one function is the handler under test, and the secrets it wrote."""

    def __init__(self, handler: Any, secrets: Any) -> None:
        self.handler = handler
        self.secrets = secrets
        self.events: list[dict[str, Any]] = []

    # boto3's Lambda client
    def invoke(self, FunctionName: str, Payload: bytes, **_: Any) -> dict[str, Any]:  # noqa: N803
        assert FunctionName == FUNCTION
        event = json.loads(Payload)
        self.events.append(event)
        try:
            answer = self.handler.handler(event, None)
        except Exception as error:  # noqa: BLE001 - what Lambda does with a raised error
            body = json.dumps({"errorMessage": str(error)}).encode()
            return {"FunctionError": "Unhandled", "Payload": io.BytesIO(body)}
        return {"Payload": io.BytesIO(json.dumps(answer).encode())}

    # boto3's Secrets Manager client
    def get_secret_value(self, SecretId: str) -> dict[str, Any]:  # noqa: N803
        return self.secrets.get_secret_value(SecretId=SecretId)

    # boto3's session
    def client(self, service: str) -> TheFunction:
        assert service in ("lambda", "secretsmanager")
        return self

    def sent(self, action: str) -> list[dict[str, Any]]:
        return [event for event in self.events if event["action"] == action]


@pytest.fixture()
def function(handler_module, secrets_manager, monkeypatch):  # noqa: F811 - the fixtures imported above
    monkeypatch.setenv("IDP_USER_SECRET_PREFIX", SECRET_PREFIX)
    handler_module.handler({"action": "initialize"}, None)
    return TheFunction(handler_module, secrets_manager)


def _account(keycloak, login: str) -> dict[str, Any]:
    return next(user for user in keycloak.users.values() if user["username"] == login)


def test_the_end_to_end_run_opens_and_removes_its_user(function, keycloak, e2e_fixtures):
    names = e2e_fixtures.Names("coa3", "v3")
    made = e2e_fixtures.provision_viewer(function, names, RUN_ID)

    account = _account(keycloak, f"e2e-{RUN_ID}")
    assert made["email"] == account["email"] == f"e2e-viewer-{RUN_ID}@example.com"
    assert made["password"] == function.secrets.values[f"{SECRET_PREFIX}e2e-{RUN_ID}"]
    assert function.sent("add-user")[0]["username"] == names.viewer_username(RUN_ID)

    again = e2e_fixtures.provision_viewer(function, names, RUN_ID)
    assert again["password"] != made["password"] and len(keycloak.users) == 2  # the administrator and this one

    assert e2e_fixtures.remove_viewer(function, names, RUN_ID)["deleted"] is True
    assert len(keycloak.users) == 1 and not [name for name in function.secrets.values if name.startswith(SECRET_PREFIX)]


def test_an_end_to_end_run_id_too_long_for_a_login_name_is_refused_by_the_function(function, keycloak, e2e_fixtures):
    names = e2e_fixtures.Names("coa3", "v3")
    longest = "r" * 28
    assert e2e_fixtures.provision_viewer(function, names, longest)["email"] == f"e2e-viewer-{longest}@example.com"
    with pytest.raises(RuntimeError, match="did not do 'add-user'.*a login name must be 3 to 32 characters"):
        e2e_fixtures.provision_viewer(function, names, "r" * 29)
    assert len(keycloak.users) == 2  # the administrator and the first one: nothing was opened for the refused name


def test_the_acceptance_run_opens_asks_about_disables_and_removes_its_member(function, keycloak, acceptance_aws):
    directory = acceptance_aws.Directory(
        lambda_=function,
        secrets=function,
        function=FUNCTION,
        user_secret_prefix=SECRET_PREFIX,
        initial_admin_secret=f"{DEPLOYMENT}-idp/initial-admin-password",
    )
    email = f"lpcoa-acc-{RUN_ID}@example.com"

    temporary = directory.add_user(email)
    account = _account(keycloak, f"lpcoa-acc-{RUN_ID}")
    assert account["email"] == email and temporary == function.secrets.values[f"{SECRET_PREFIX}lpcoa-acc-{RUN_ID}"]

    known = directory.get_user(email)
    assert known["exists"] is True and known["id"] == account["id"] and known["enabled"] is True
    assert directory.disable_user(email) == {
        "username": f"lpcoa-acc-{RUN_ID}",
        "email": email,
        "found": True,
        "enabled": False,
    }
    assert directory.get_user(email)["enabled"] is False
    # Opened again for another round: a new temporary password, and - its own action - enabled again.
    assert directory.add_user(email) != temporary and directory.get_user(email)["enabled"] is True

    assert directory.delete_user(email)["deleted"] is True
    assert directory.get_user(email)["exists"] is False
    assert not [name for name in function.secrets.values if name.startswith(SECRET_PREFIX)]
    assert [event["action"] for event in function.events] == [
        "add-user",
        "get-user",
        "disable-user",
        "get-user",
        "add-user",
        "enable-user",
        "get-user",
        "delete-user",
        "get-user",
    ]


@pytest.mark.parametrize("tag", ["a", "b", "out", "exp", "mix", "lock", "c00", "c99"])
def test_the_acceptance_runs_other_members_fit_a_login_name(function, keycloak, acceptance_aws, tag):
    """The run opens further members as ``lpcoa-acc-<run id>-<tag>``: with an unnamed run that is still a login name.

    A login name is at most 32 characters, so a named run id longer than 17 characters is refused for these
    (and one longer than 22 for the first member): by the function, which says why.
    """
    directory = acceptance_aws.Directory(function, function, FUNCTION, SECRET_PREFIX, "unused")
    email = f"lpcoa-acc-{RUN_ID}-{tag}@example.com"
    directory.add_user(email)
    assert _account(keycloak, f"lpcoa-acc-{RUN_ID}-{tag}")["email"] == email
    with pytest.raises(acceptance_aws.AwsError, match="add-user"):
        directory.add_user(f"lpcoa-acc-{'r' * 18}-{tag[:1]}xxx@example.com")


def test_every_request_the_callers_send_is_one_the_function_takes(function, e2e_fixtures, acceptance_aws):
    """The shapes alone, without the provider: what each caller sends passes the function's own validation."""
    names = e2e_fixtures.Names("coa3", "v3")
    e2e_fixtures.provision_viewer(function, names, RUN_ID)
    e2e_fixtures.remove_viewer(function, names, RUN_ID)
    directory = acceptance_aws.Directory(function, function, FUNCTION, SECRET_PREFIX, "unused")
    directory.add_user(f"lpcoa-acc-{RUN_ID}@example.com")

    opened = [function.handler.user_request(event) for event in function.sent("add-user")]
    assert [(request["username"], request["email"]) for request in opened] == [
        (f"e2e-{RUN_ID}", f"e2e-viewer-{RUN_ID}@example.com"),
        (f"lpcoa-acc-{RUN_ID}", f"lpcoa-acc-{RUN_ID}@example.com"),
    ]
    assert all(request["resetPassword"] is True for request in opened)
    assert function.handler.user_request(function.sent("delete-user")[0]) == {
        "email": f"e2e-viewer-{RUN_ID}@example.com"
    }
