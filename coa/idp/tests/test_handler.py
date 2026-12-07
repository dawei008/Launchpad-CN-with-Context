# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The initializer Lambda: CloudFormation events and operator actions; secrets stay in Secrets Manager."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import pytest

from .conftest import BOOTSTRAP_ID, BOOTSTRAP_SECRET

ADMIN_EMAIL = "admin@example.com"
ADMIN_PASSWORD = "first-admin-password"  # noqa: S105 - test fixture value
BOOTSTRAP_ARN = "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:coa/idp/bootstrap"
ADMIN_ARN = "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:coa/idp/admin"


class FakeSecrets:
    """In-memory Secrets Manager with the exception types the handler catches."""

    class exceptions:  # noqa: N801
        class ResourceExistsException(Exception):
            pass

        class ResourceNotFoundException(Exception):
            pass

    def __init__(self) -> None:
        self.values: dict[str, str] = {BOOTSTRAP_ARN: BOOTSTRAP_SECRET, ADMIN_ARN: ADMIN_PASSWORD}
        self.deleted: list[str] = []

    def get_secret_value(self, SecretId: str) -> dict[str, Any]:  # noqa: N803
        return {"SecretString": self.values[SecretId]}

    def create_secret(self, Name: str, SecretString: str, Description: str) -> None:  # noqa: N803
        if Name in self.values:
            raise self.exceptions.ResourceExistsException(Name)
        self.values[Name] = SecretString

    def put_secret_value(self, SecretId: str, SecretString: str) -> None:  # noqa: N803
        self.values[SecretId] = SecretString

    def delete_secret(self, SecretId: str, ForceDeleteWithoutRecovery: bool) -> None:  # noqa: N803
        if SecretId not in self.values:
            raise self.exceptions.ResourceNotFoundException(SecretId)
        del self.values[SecretId]
        self.deleted.append(SecretId)


@pytest.fixture()
def secrets_manager():
    return FakeSecrets()


@pytest.fixture()
def handler_module(keycloak, secrets_manager, monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", "cn-northwest-1")
    monkeypatch.setenv("IDP_INTERNAL_URL", keycloak.base_url)
    monkeypatch.setenv("IDP_ENTRY_ORIGIN", "https://198.51.100.7:8443")
    monkeypatch.setenv("IDP_BOOTSTRAP_CLIENT_ID", BOOTSTRAP_ID)
    monkeypatch.setenv("IDP_BOOTSTRAP_SECRET_ARN", BOOTSTRAP_ARN)
    monkeypatch.setenv("IDP_ADMIN_EMAIL", ADMIN_EMAIL)
    monkeypatch.setenv("IDP_ADMIN_PASSWORD_SECRET_ARN", ADMIN_ARN)
    monkeypatch.setenv("IDP_USER_SECRET_PREFIX", "coa-dev/idp/users/")
    import handler

    monkeypatch.setattr(handler, "_secrets_client", secrets_manager)
    handler.sent = []
    monkeypatch.setattr(
        handler,
        "_send_cloudformation_response",
        lambda event, status, data, reason: handler.sent.append({"Status": status, "Data": data, "Reason": reason}),
    )
    return handler


def _cfn(request_type: str, **extra: Any) -> dict[str, Any]:
    return {
        "RequestType": request_type,
        "ResponseURL": "https://cloudformation-custom-resource-response.invalid/presigned",
        "StackId": "arn:aws-cn:cloudformation:cn-northwest-1:123456789012:stack/coa/guid",
        "RequestId": "request-1",
        "LogicalResourceId": "IdpInitialization",
        "ResourceProperties": {"AdminEmail": ADMIN_EMAIL},
        **extra,
    }


class TestCloudFormation:
    def test_create_initializes_and_reports_success_with_the_oidc_values(self, handler_module, keycloak):
        handler_module.handler(_cfn("Create"), None)
        assert handler_module.sent == [
            {
                "Status": "SUCCESS",
                "Reason": "ok",
                "Data": {
                    "Issuer": "https://198.51.100.7:8443/idp/realms/platform",
                    "ClientId": "coa-mcp-cli",
                    "GroupClaim": "groups",
                    "AdminGroup": "Admin",
                },
            }
        ]
        (stored,) = keycloak.passwords.values()
        assert stored == {"type": "password", "value": ADMIN_PASSWORD, "temporary": True}

    def test_update_does_not_reset_the_password(self, handler_module, keycloak, secrets_manager):
        handler_module.handler(_cfn("Create"), None)
        secrets_manager.values[ADMIN_ARN] = "changed-in-secrets-manager"
        handler_module.handler(_cfn("Update", PhysicalResourceId="coa-idp-init-coa"), None)
        assert [r["Status"] for r in handler_module.sent] == ["SUCCESS", "SUCCESS"]
        (stored,) = keycloak.passwords.values()
        assert stored["value"] == ADMIN_PASSWORD

    def test_update_with_a_new_admin_email_demotes_the_previous_admin(self, handler_module, keycloak, monkeypatch):
        handler_module.handler(_cfn("Create"), None)
        monkeypatch.setenv("IDP_ADMIN_EMAIL", "owner@example.com")
        handler_module.handler(
            _cfn(
                "Update",
                ResourceProperties={"AdminEmail": "owner@example.com"},
                OldResourceProperties={"AdminEmail": ADMIN_EMAIL},
            ),
            None,
        )
        assert keycloak.group_names_of("owner@example.com") == ["Admin"]
        assert keycloak.group_names_of(ADMIN_EMAIL) == []

    def test_a_deployment_that_names_the_administrator_by_login_name_only(self, handler_module, keycloak, monkeypatch):
        monkeypatch.delenv("IDP_ADMIN_EMAIL")
        monkeypatch.setenv("IDP_ADMIN_USERNAME", "admin")

        handler_module.handler(_cfn("Create", ResourceProperties={"AdminUsername": "admin", "AdminEmail": ""}), None)

        assert [r["Status"] for r in handler_module.sent] == ["SUCCESS"]
        (user,) = keycloak.users.values()
        assert (user["username"], user["email"], user["emailVerified"]) == ("admin", "admin@platform.invalid", True)
        assert keycloak.group_names_of("admin@platform.invalid") == ["Admin"]
        assert keycloak.passwords[user["id"]]["temporary"] is True

    def test_a_deployment_that_names_neither_fails_with_the_reason(self, handler_module, keycloak, monkeypatch):
        monkeypatch.delenv("IDP_ADMIN_EMAIL")
        handler_module.handler(_cfn("Create", ResourceProperties={}), None)
        assert [r["Status"] for r in handler_module.sent] == ["FAILED"]
        assert "login name or an e-mail" in handler_module.sent[0]["Reason"]
        assert "platform" not in keycloak.realms

    def test_admin_in_the_e_mail_variable_fails_with_the_reason_and_creates_nothing(
        self, handler_module, keycloak, monkeypatch
    ):
        monkeypatch.setenv("IDP_ADMIN_EMAIL", "admin")
        handler_module.handler(_cfn("Create", ResourceProperties={"AdminEmail": "admin"}), None)
        assert [r["Status"] for r in handler_module.sent] == ["FAILED"]
        assert "not an e-mail address: 'admin'" in handler_module.sent[0]["Reason"]
        assert keycloak.users == {}

    def test_update_from_an_e_mail_named_administrator_to_a_login_name_demotes_the_old_account(
        self, handler_module, keycloak, monkeypatch
    ):
        handler_module.handler(_cfn("Create"), None)
        monkeypatch.delenv("IDP_ADMIN_EMAIL")
        monkeypatch.setenv("IDP_ADMIN_USERNAME", "admin")
        handler_module.handler(
            _cfn(
                "Update",
                ResourceProperties={"AdminUsername": "admin", "AdminEmail": ""},
                OldResourceProperties={"AdminUsername": "", "AdminEmail": ADMIN_EMAIL},
            ),
            None,
        )
        assert keycloak.group_names_of("admin@platform.invalid") == ["Admin"]
        assert keycloak.group_names_of(ADMIN_EMAIL) == []

    def test_update_with_the_same_login_name_demotes_nobody(self, handler_module, keycloak, monkeypatch):
        monkeypatch.delenv("IDP_ADMIN_EMAIL")
        monkeypatch.setenv("IDP_ADMIN_USERNAME", "admin")
        properties = {"AdminUsername": "admin", "AdminEmail": ""}
        handler_module.handler(_cfn("Create", ResourceProperties=properties), None)
        handler_module.handler(_cfn("Update", ResourceProperties=properties, OldResourceProperties=properties), None)
        assert [r["Status"] for r in handler_module.sent] == ["SUCCESS", "SUCCESS"]
        assert keycloak.group_names_of("admin@platform.invalid") == ["Admin"]
        assert len(keycloak.users) == 1

    def test_delete_does_not_touch_the_provider_and_reports_success(self, handler_module, keycloak):
        handler_module.handler(_cfn("Delete", PhysicalResourceId="coa-idp-init-coa"), None)
        assert handler_module.sent == [{"Status": "SUCCESS", "Data": {}, "Reason": "ok"}]
        assert keycloak.token_requests == 0

    def test_a_failure_is_reported_to_cloudformation_instead_of_left_hanging(
        self, handler_module, monkeypatch, secrets_manager
    ):
        secrets_manager.values[BOOTSTRAP_ARN] = "wrong-bootstrap-secret"
        result = handler_module.handler(_cfn("Create"), None)
        assert result == {"Status": "FAILED"}
        (sent,) = handler_module.sent
        assert sent["Status"] == "FAILED"
        assert "bootstrap admin login failed: HTTP 401" in sent["Reason"]
        assert "wrong-bootstrap-secret" not in sent["Reason"]

    def test_an_unexpected_error_is_reported_by_type_only(self, handler_module, monkeypatch):
        def boom(**_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("detail that might hold " + ADMIN_PASSWORD)

        monkeypatch.setattr(handler_module, "_initialize", boom)
        handler_module.handler(_cfn("Create"), None)
        (sent,) = handler_module.sent
        assert sent["Status"] == "FAILED"
        assert sent["Reason"].endswith("RuntimeError")
        assert ADMIN_PASSWORD not in sent["Reason"]

    def test_no_secret_reaches_the_response_or_the_log(self, handler_module, caplog):
        with caplog.at_level(logging.INFO):
            handler_module.handler(_cfn("Create"), None)
        text = json.dumps(handler_module.sent) + caplog.text
        assert ADMIN_PASSWORD not in text
        assert BOOTSTRAP_SECRET not in text


class TestCloudFormationResponse:
    """The reply CloudFormation waits for, sent to its pre-signed URL."""

    def test_the_response_document_is_put_to_the_response_url(self, keycloak, secrets_manager, monkeypatch):
        import http.server
        import threading

        received: list[tuple[str, dict[str, str], dict[str, Any]]] = []

        class Receiver(http.server.BaseHTTPRequestHandler):
            def do_PUT(self) -> None:  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.path, dict(self.headers.items()), json.loads(body)))
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                return

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            import handler

            # The realm is fixed; a variable that names another one changes nothing.
            monkeypatch.setenv("IDP_REALM", "coa")
            event = _cfn("Create", ResponseURL=f"http://127.0.0.1:{server.server_address[1]}/presigned?sig=abc")
            handler._send_cloudformation_response(event, "SUCCESS", {"Issuer": "i"}, "ok")
        finally:
            server.shutdown()
            server.server_close()

        ((path, headers, document),) = received
        assert path == "/presigned?sig=abc"
        assert headers["Content-Type"] == ""
        assert document == {
            "Status": "SUCCESS",
            "Reason": "ok",
            "PhysicalResourceId": "coa-idp-init-platform",
            "StackId": event["StackId"],
            "RequestId": "request-1",
            "LogicalResourceId": "IdpInitialization",
            "NoEcho": False,
            "Data": {"Issuer": "i"},
        }


class TestOperatorActions:
    def test_initialize_with_reset_takes_the_password_from_secrets_manager(
        self, handler_module, keycloak, secrets_manager
    ):
        handler_module.handler({"action": "initialize"}, None)
        secrets_manager.values[ADMIN_ARN] = "rotated-admin-password"
        handler_module.handler({"action": "initialize", "resetAdminPassword": True}, None)
        (stored,) = keycloak.passwords.values()
        assert stored["value"] == "rotated-admin-password"

    def test_add_user_stores_a_temporary_password_and_returns_only_its_name(
        self, handler_module, keycloak, secrets_manager, caplog
    ):
        handler_module.handler({"action": "initialize"}, None)
        with caplog.at_level(logging.INFO):
            response = handler_module.handler(
                {"action": "add-user", "username": "Analyst", "email": "Analyst@Example.com", "groups": ["Analysts"]},
                None,
            )

        assert response == {
            "username": "analyst",
            "email": "analyst@example.com",
            "created": True,
            "enabled": True,
            "groups": ["Analysts"],
            "passwordSecretName": "coa-dev/idp/users/analyst",
        }
        password = secrets_manager.values["coa-dev/idp/users/analyst"]
        user_id, user = next((i, u) for i, u in keycloak.users.items() if u["email"] == "analyst@example.com")
        # The login name is the name, not the address.
        assert user["username"] == "analyst" and user["emailVerified"] is True
        assert keycloak.passwords[user_id] == {"type": "password", "value": password, "temporary": True}
        assert keycloak.group_names_of("analyst@example.com") == ["Analysts"]
        assert password not in json.dumps(response) + caplog.text

    def test_add_user_again_only_updates_groups(self, handler_module, keycloak, secrets_manager):
        handler_module.handler({"action": "initialize"}, None)
        handler_module.handler({"action": "add-user", "username": "ann", "email": "a@example.com"}, None)
        before = secrets_manager.values["coa-dev/idp/users/ann"]
        response = handler_module.handler(
            {"action": "add-user", "username": "ann", "email": "a@example.com", "groups": ["Admin"]}, None
        )
        assert response["created"] is False
        assert response["passwordSecretName"] is None
        assert secrets_manager.values["coa-dev/idp/users/ann"] == before
        assert keycloak.group_names_of("a@example.com") == ["Admin"]

    def test_add_user_with_reset_replaces_the_stored_password(self, handler_module, keycloak, secrets_manager):
        handler_module.handler({"action": "initialize"}, None)
        handler_module.handler({"action": "add-user", "username": "ann", "email": "a@example.com"}, None)
        before = secrets_manager.values["coa-dev/idp/users/ann"]
        response = handler_module.handler({"action": "add-user", "username": "ann", "resetPassword": True}, None)
        after = secrets_manager.values["coa-dev/idp/users/ann"]
        assert response["passwordSecretName"] == "coa-dev/idp/users/ann"
        assert after != before
        user_id = next(i for i, u in keycloak.users.items() if u["email"] == "a@example.com")
        assert keycloak.passwords[user_id]["value"] == after

    def test_the_secret_is_named_by_the_login_name(self, handler_module):
        assert handler_module.user_secret_name("ops.lead-2") == "coa-dev/idp/users/ops.lead-2"
        for not_a_login_name in ("o'brien+x@example.com", "../initial-admin-password", "a/b", ""):
            with pytest.raises(ValueError):
                handler_module.user_secret_name(not_a_login_name)

    def test_delete_user_removes_the_user_and_its_secret(self, handler_module, keycloak, secrets_manager):
        handler_module.handler({"action": "initialize"}, None)
        handler_module.handler({"action": "add-user", "username": "ann", "email": "a@example.com"}, None)
        response = handler_module.handler({"action": "delete-user", "username": "ann"}, None)
        assert response == {"username": "ann", "email": "a@example.com", "deleted": True}
        assert "coa-dev/idp/users/ann" not in secrets_manager.values
        assert [u["email"] for u in keycloak.users.values()] == [ADMIN_EMAIL]
        again = handler_module.handler({"action": "delete-user", "username": "ann"}, None)
        assert again == {"username": "ann", "deleted": False}

    def test_an_unknown_action_is_refused(self, handler_module):
        with pytest.raises(ValueError, match="unknown action"):
            handler_module.handler({"action": "drop-everything"}, None)


class FakeDynamoDB:
    """The control items of the service runtimes' table: get_item and the two update shapes the handler sends."""

    class exceptions:  # noqa: N801
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self) -> None:
        self.items: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.fail: Exception | None = None
        self.calls: list[str] = []

    def _key(self, table: str, key: dict[str, Any]) -> tuple[str, str, str]:
        return (table, key["pk"]["S"], key["sk"]["S"])

    def get_item(self, TableName: str, Key: dict[str, Any], ConsistentRead: bool) -> dict[str, Any]:  # noqa: N803
        self.calls.append("get_item")
        assert ConsistentRead is True
        if self.fail:
            raise self.fail
        item = self.items.get(self._key(TableName, Key))
        return {"Item": item} if item else {}

    def update_item(self, TableName: str, Key: dict[str, Any], UpdateExpression: str, **rest: Any) -> None:  # noqa: N803
        self.calls.append("update_item")
        if self.fail:
            raise self.fail
        names = rest.get("ExpressionAttributeNames", {})
        values = rest.get("ExpressionAttributeValues", {})
        item = self.items.setdefault(self._key(TableName, Key), dict(Key))
        clauses = re.findall(r"(SET|REMOVE) (.*?)(?= REMOVE | SET |$)", UpdateExpression)
        assert clauses, UpdateExpression
        for kind, body in clauses:
            for part in body.split(", "):
                if kind == "SET":
                    name, value = part.split(" = ")
                    item[names[name]] = values[value]
                else:
                    item.pop(names[part], None)


class FakeSsm:
    class exceptions:  # noqa: N801
        class ParameterNotFound(Exception):
            pass

    def __init__(self) -> None:
        self.parameters: dict[str, str] = {}

    def get_parameter(self, Name: str) -> dict[str, Any]:  # noqa: N803
        if Name not in self.parameters:
            raise self.exceptions.ParameterNotFound(Name)
        return {"Parameter": {"Value": self.parameters[Name]}}


SERVICE_SECRET = "coa-dev-idp/service/launchpad"  # noqa: S105 - a secret's name
RATE_TABLE = "coa-dev-mcp-service-calls"
RUNTIME_PARAMETER = "/coa/mcp/service/launchpad/runtime-arn"
RUNTIME_ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/coa_dev_mcp_svc_launchpad-AbCd123456"


@pytest.fixture()
def service(handler_module, monkeypatch):
    """The handler with the service-identity settings, a fake table and fake SSM; the realm is initialized."""
    monkeypatch.setenv("IDP_SERVICE_SECRET_PREFIX", "coa-dev-idp/service/")
    monkeypatch.setenv("IDP_SERVICE_RATE_TABLE", RATE_TABLE)
    monkeypatch.setenv("IDP_SERVICE_RUNTIME_PARAMETER_PREFIX", "/coa/mcp/service/")
    table, ssm = FakeDynamoDB(), FakeSsm()
    monkeypatch.setattr(handler_module, "_dynamodb_client", table)
    monkeypatch.setattr(handler_module, "_ssm_client", ssm)
    handler_module.handler({"action": "initialize"}, None)
    handler_module.table = table
    handler_module.ssm = ssm
    return handler_module


def _control(handler_module: Any, principal: str) -> dict[str, Any] | None:
    return handler_module.table.items.get((RATE_TABLE, f"SERVICE#{principal}", "CONTROL"))


def _enabled(handler_module: Any, principal: str) -> Any:
    item = _control(handler_module, principal)
    return None if item is None or "enabled" not in item else item["enabled"]["BOOL"]


CALLER_PARAMETER = "/coa/mcp/service/launchpad/caller-role-arn"
CALLER_ROLE = "arn:aws-cn:iam::123456789012:role/launchpad-gateway-role-cn-northwest-1"


def _verify(
    handler_module: Any,
    principal: str,
    runtime_arn: str = RUNTIME_ARN,
    deployed: str = RUNTIME_ARN,
    caller: str = CALLER_ROLE,
    configured_caller: str = CALLER_ROLE,
) -> None:
    """What the stack and ``cn_service_runtime_policy.py verify`` leave behind."""
    handler_module.ssm.parameters[RUNTIME_PARAMETER] = deployed
    handler_module.ssm.parameters[CALLER_PARAMETER] = configured_caller
    key = (RATE_TABLE, f"SERVICE#{principal}", "CONTROL")
    item = handler_module.table.items.setdefault(key, {"pk": {"S": key[1]}, "sk": {"S": "CONTROL"}})
    item["verifiedRuntimeArn"] = {"S": runtime_arn}
    item["verifiedCallerRoleArn"] = {"S": caller}


class TestServiceIdentities:
    def test_add_creates_a_client_that_can_only_ask_for_a_token_as_itself(self, service, keycloak):
        response = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        client = keycloak.client("coa-mcp-service-launchpad")
        assert client["publicClient"] is False
        assert client["serviceAccountsEnabled"] is True
        assert client["clientAuthenticatorType"] == "client-secret"
        for flow in ("standardFlowEnabled", "implicitFlowEnabled", "directAccessGrantsEnabled"):
            assert client[flow] is False
        assert client["fullScopeAllowed"] is False
        assert client["redirectUris"] == []
        assert client["webOrigins"] == []
        assert client["attributes"]["access.token.lifespan"] == "300"
        # Created disabled: no token can be had before enable-service-identity.
        assert client["enabled"] is False
        assert response["created"] is True
        assert response["clientId"] == "coa-mcp-service-launchpad"
        assert response["audience"] == "coa-mcp-service"
        assert response["principal"] == keycloak.service_accounts[client["id"]]

    def test_the_token_carries_the_service_audience_and_no_scope_beyond_basic(self, service, keycloak):
        service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        internal_id = keycloak.client("coa-mcp-service-launchpad")["id"]
        (mapper,) = keycloak.mappers[internal_id].values()
        assert mapper["protocolMapper"] == "oidc-audience-mapper"
        assert mapper["config"]["included.custom.audience"] == "coa-mcp-service"
        assert mapper["config"]["access.token.claim"] == "true"
        # No group mapper: a service token has no groups claim.
        assert not any(
            m["protocolMapper"] == "oidc-group-membership-mapper" for m in keycloak.mappers[internal_id].values()
        )
        assert [scope["name"] for scope in keycloak.default_scopes[internal_id]] == ["basic"]
        assert keycloak.optional_scopes[internal_id] == []

    def test_the_web_client_is_not_changed_by_adding_a_service_identity(self, service, keycloak):
        before = json.dumps(keycloak.client("coa-mcp-cli"), sort_keys=True)
        scopes_before = list(keycloak.default_scopes[keycloak.client("coa-mcp-cli")["id"]])
        service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        assert json.dumps(keycloak.client("coa-mcp-cli"), sort_keys=True) == before
        assert keycloak.default_scopes[keycloak.client("coa-mcp-cli")["id"]] == scopes_before
        assert len(scopes_before) == 6

    def test_the_credentials_go_to_secrets_manager_and_nowhere_else(self, service, keycloak, secrets_manager, caplog):
        with caplog.at_level(logging.INFO):
            response = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        assert response["credentialsSecretName"] == SERVICE_SECRET
        stored = json.loads(secrets_manager.values[SERVICE_SECRET])
        client_secret = keycloak.client_secrets[keycloak.client("coa-mcp-service-launchpad")["id"]]
        assert stored == {
            "clientId": "coa-mcp-service-launchpad",
            "clientSecret": client_secret,
            "tokenEndpoint": "https://198.51.100.7:8443/idp/realms/platform/protocol/openid-connect/token",
            "audience": "coa-mcp-service",
        }
        assert client_secret not in json.dumps(response) + caplog.text
        assert set(response) == {"name", "created", "clientId", "principal", "audience", "credentialsSecretName"}

    def test_add_does_not_enable_anything(self, service):
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        assert _control(service, added["principal"]) is None
        assert service.table.calls == []

    def test_add_again_keeps_the_secret_the_principal_and_a_disabled_state(self, service, keycloak, secrets_manager):
        first = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        before = secrets_manager.values[SERVICE_SECRET]
        service.handler({"action": "disable-service-identity", "name": "launchpad"}, None)
        again = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        assert again["created"] is False
        assert again["principal"] == first["principal"]
        assert secrets_manager.values[SERVICE_SECRET] == before
        assert keycloak.client("coa-mcp-service-launchpad")["enabled"] is False
        assert _enabled(service, first["principal"]) is False
        assert len([c for c in keycloak.clients.values() if c["clientId"] == "coa-mcp-service-launchpad"]) == 1
        internal_id = keycloak.client("coa-mcp-service-launchpad")["id"]
        assert len(keycloak.mappers[internal_id]) == 1
        # Settings the server keeps on the client survive the re-apply.
        assert keycloak.client("coa-mcp-service-launchpad")["attributes"]["server.default"] == "kept"

    def test_rotate_replaces_the_secret_under_the_same_name(self, service, keycloak, secrets_manager, caplog):
        service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        before = json.loads(secrets_manager.values[SERVICE_SECRET])
        with caplog.at_level(logging.INFO):
            response = service.handler({"action": "rotate-service-identity", "name": "launchpad"}, None)
        after = json.loads(secrets_manager.values[SERVICE_SECRET])
        assert response == {"name": "launchpad", "rotated": True, "credentialsSecretName": SERVICE_SECRET}
        assert after["clientSecret"] != before["clientSecret"]
        assert after["clientSecret"] == keycloak.client_secrets[keycloak.client("coa-mcp-service-launchpad")["id"]]
        assert {**after, "clientSecret": ""} == {**before, "clientSecret": ""}
        assert after["clientSecret"] not in json.dumps(response) + caplog.text

    # ── enabling: the last step, and only for a runtime whose policy was verified ──

    def test_enable_is_refused_until_the_policy_was_verified_for_the_deployed_runtime(self, service, keycloak):
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        principal = added["principal"]
        service.handler({"action": "disable-service-identity", "name": "launchpad"}, None)

        def refused(match: str) -> None:
            with pytest.raises(ValueError, match=match):
                service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)
            assert _enabled(service, principal) is False
            assert keycloak.client("coa-mcp-service-launchpad")["enabled"] is False

        # No runtime deployed.
        refused("no service runtime is deployed")
        # Deployed, never verified.
        service.ssm.parameters[RUNTIME_PARAMETER] = RUNTIME_ARN
        service.ssm.parameters[CALLER_PARAMETER] = CALLER_ROLE
        refused("has not been verified for the deployed runtime")
        # Verified for another caller role than the one configured now.
        _verify(service, principal, configured_caller=CALLER_ROLE.replace("launchpad-gateway", "another-gateway"))
        refused("has not been verified for the deployed runtime and the configured caller role")
        # A verification that records no caller role.
        _verify(service, principal)
        del _control(service, principal)["verifiedCallerRoleArn"]
        refused("has not been verified")
        # An empty caller role never matches, on either side.
        _verify(service, principal, caller="", configured_caller="")
        refused("has not been verified")
        # The stack's caller parameter is missing.
        _verify(service, principal)
        del service.ssm.parameters[CALLER_PARAMETER]
        refused("no service runtime is deployed")
        # Verified, then the runtime was replaced by a deployment.
        _verify(service, principal, deployed=RUNTIME_ARN.replace("AbCd123456", "NewRuntime1"))
        refused("has not been verified for the deployed runtime")
        # An empty parameter never matches.
        _verify(service, principal, runtime_arn="", deployed="")
        refused("has not been verified for the deployed runtime")

    def test_enable_after_verification_enables_the_client_then_the_control_item(self, service, keycloak, monkeypatch):
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        principal = added["principal"]
        service.handler({"action": "disable-service-identity", "name": "launchpad"}, None)
        _verify(service, principal)
        order: list[str] = []
        real_update = service.table.update_item
        real_switch = service.idp_init.set_service_client_enabled

        def update_item(**kwargs: Any) -> None:
            order.append("control")
            real_update(**kwargs)

        def switch(*args: Any) -> Any:
            order.append("client")
            return real_switch(*args)

        monkeypatch.setattr(service.table, "update_item", update_item)
        monkeypatch.setattr(service.idp_init, "set_service_client_enabled", switch)
        response = service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)
        assert order == ["client", "control"]
        assert response == {"name": "launchpad", "principal": principal, "enabled": True, "control": "enabled"}
        assert _enabled(service, principal) is True
        assert keycloak.client("coa-mcp-service-launchpad")["enabled"] is True
        # The verification record is kept: the runtime compares it at every call.
        assert _control(service, principal)["verifiedRuntimeArn"] == {"S": RUNTIME_ARN}

    def test_enable_needs_the_table_and_the_parameter_prefix(self, service, monkeypatch):
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        _verify(service, added["principal"])
        for variable in ("IDP_SERVICE_RUNTIME_PARAMETER_PREFIX", "IDP_SERVICE_RATE_TABLE"):
            with monkeypatch.context() as patch:
                patch.delenv(variable)
                with pytest.raises(ValueError, match="enabling needs"):
                    service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)
        assert _enabled(service, added["principal"]) is None

    def test_enable_before_the_table_exists_is_refused(self, service):
        service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        service.ssm.parameters[RUNTIME_PARAMETER] = RUNTIME_ARN
        service.table.fail = service.table.exceptions.ResourceNotFoundException("no such table")
        with pytest.raises(ValueError, match="no service runtime is deployed"):
            service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)

    # ── disabling ──

    def test_disable_marks_the_control_item_before_it_disables_the_client(self, service, keycloak, monkeypatch):
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        _verify(service, added["principal"])
        service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)
        order: list[str] = []
        real_update = service.table.update_item
        real_switch = service.idp_init.set_service_client_enabled

        def update_item(**kwargs: Any) -> None:
            order.append("control")
            real_update(**kwargs)

        def switch(*args: Any) -> Any:
            order.append("client")
            return real_switch(*args)

        monkeypatch.setattr(service.table, "update_item", update_item)
        monkeypatch.setattr(service.idp_init, "set_service_client_enabled", switch)
        response = service.handler({"action": "disable-service-identity", "name": "launchpad"}, None)
        assert order == ["control", "client"]
        assert response == {
            "name": "launchpad",
            "principal": added["principal"],
            "enabled": False,
            "control": "disabled",
        }
        assert _enabled(service, added["principal"]) is False
        assert keycloak.client("coa-mcp-service-launchpad")["enabled"] is False
        # Disabling keeps the verification and any limits: only the switch changes.
        assert _control(service, added["principal"])["verifiedRuntimeArn"] == {"S": RUNTIME_ARN}

    def test_the_control_item_is_disabled_even_when_the_client_cannot_be(self, service, keycloak, monkeypatch):
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        _verify(service, added["principal"])
        service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)

        def broken(*_: Any) -> Any:
            raise service.idp_init.IdpError("PUT failed: HTTP 500", 500)

        monkeypatch.setattr(service.idp_init, "set_service_client_enabled", broken)
        with pytest.raises(service.idp_init.IdpError):
            service.handler({"action": "disable-service-identity", "name": "launchpad"}, None)
        assert _enabled(service, added["principal"]) is False

    def test_delete_leaves_it_disabled_and_removes_client_and_secret(self, service, keycloak, secrets_manager):
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        _verify(service, added["principal"])
        service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)
        response = service.handler({"action": "delete-service-identity", "name": "launchpad"}, None)
        assert response == {
            "name": "launchpad",
            "principal": added["principal"],
            "deleted": True,
            "control": "disabled",
        }
        assert _enabled(service, added["principal"]) is False
        assert not any(c["clientId"] == "coa-mcp-service-launchpad" for c in keycloak.clients.values())
        assert SERVICE_SECRET not in secrets_manager.values
        again = service.handler({"action": "delete-service-identity", "name": "launchpad"}, None)
        assert again == {"name": "launchpad", "principal": None, "deleted": False, "control": "not-found"}

    def test_a_new_identity_after_a_delete_is_a_new_principal_and_starts_disabled(self, service):
        first = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        service.handler({"action": "delete-service-identity", "name": "launchpad"}, None)
        second = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        assert second["principal"] != first["principal"]
        assert second["created"] is True
        assert _control(service, second["principal"]) is None

    def test_without_a_table_the_client_is_still_disabled_and_the_response_says_so(
        self, service, keycloak, monkeypatch
    ):
        service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        monkeypatch.delenv("IDP_SERVICE_RATE_TABLE")
        response = service.handler({"action": "disable-service-identity", "name": "launchpad"}, None)
        assert response["control"] == "not-configured"
        assert keycloak.client("coa-mcp-service-launchpad")["enabled"] is False
        assert service.table.items == {}

    def test_before_the_first_service_runtime_there_is_no_table_and_the_response_says_so(self, service, keycloak):
        service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        service.table.fail = service.table.exceptions.ResourceNotFoundException("no such table")
        response = service.handler({"action": "disable-service-identity", "name": "launchpad"}, None)
        assert response["control"] == "no-table"
        assert keycloak.client("coa-mcp-service-launchpad")["enabled"] is False

    # ── limits ──

    def test_limits_are_written_to_the_control_item_and_cleared_with_null(self, service):
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        principal = added["principal"]
        _verify(service, principal)
        service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)
        response = service.handler(
            {"action": "set-service-identity-limits", "name": "launchpad", "callsPerMinute": 60, "callsPerDay": 7200},
            None,
        )
        assert response == {
            "name": "launchpad",
            "principal": principal,
            "limits": {"callsPerMinute": 60, "callsPerDay": 7200},
        }
        control = _control(service, principal)
        assert control["callsPerMinute"] == {"N": "60"}
        assert control["callsPerDay"] == {"N": "7200"}
        # The switch and the verification are untouched.
        assert control["enabled"] == {"BOOL": True}
        assert control["verifiedRuntimeArn"] == {"S": RUNTIME_ARN}
        service.handler(
            {"action": "set-service-identity-limits", "name": "launchpad", "callsPerMinute": None, "callsPerDay": 9},
            None,
        )
        control = _control(service, principal)
        assert "callsPerMinute" not in control
        assert control["callsPerDay"] == {"N": "9"}
        service.handler({"action": "set-service-identity-limits", "name": "launchpad", "callsPerDay": None}, None)
        assert "callsPerDay" not in _control(service, principal)
        assert _control(service, principal)["enabled"] == {"BOOL": True}

    def test_setting_limits_does_not_enable(self, service):
        added = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        service.handler({"action": "set-service-identity-limits", "name": "launchpad", "callsPerDay": 100}, None)
        assert _enabled(service, added["principal"]) is None

    @pytest.mark.parametrize(
        "limits",
        [
            {},
            {"callsPerMinute": 0},
            {"callsPerMinute": -1},
            {"callsPerMinute": "60"},
            {"callsPerMinute": True},
            {"callsPerMinute": 1.5},
            {"callsPerMinute": 6001},
            {"callsPerDay": 1_000_001},
            {"callsPerMinute": 60, "callsPerDay": 0},
        ],
    )
    def test_a_limit_that_is_not_a_positive_integer_in_range_is_refused(self, service, limits):
        service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        with pytest.raises(ValueError, match="callsPer"):
            service.handler({"action": "set-service-identity-limits", "name": "launchpad", **limits}, None)
        assert service.table.items == {}

    def test_the_longest_name_is_accepted(self, service):
        response = service.handler({"action": "add-service-identity", "name": "x" * 16}, None)
        assert response["clientId"] == "coa-mcp-service-" + "x" * 16

    @pytest.mark.parametrize(
        "action",
        [
            "rotate-service-identity",
            "disable-service-identity",
            "enable-service-identity",
            "set-service-identity-limits",
        ],
    )
    def test_an_action_on_an_unknown_identity_is_refused(self, service, action):
        with pytest.raises(ValueError, match="no service identity named 'ghost'"):
            service.handler({"action": action, "name": "ghost", "callsPerDay": 5}, None)
        assert service.table.items == {}

    @pytest.mark.parametrize(
        "name", ["", "A", "a", "Launchpad", "launch pad", "../x", "x" * 17, "1abc", "a_b", "a-b", None]
    )
    @pytest.mark.parametrize("action", ["add", "rotate", "disable", "enable", "delete"])
    def test_a_name_outside_the_pattern_is_refused_before_anything_is_touched(self, service, keycloak, action, name):
        writes_before = len(keycloak.writes())
        with pytest.raises(ValueError, match="service identity name"):
            service.handler({"action": f"{action}-service-identity", "name": name}, None)
        assert len(keycloak.writes()) == writes_before
        assert service.table.items == {}

    def test_running_the_initializer_again_leaves_service_identities_working(self, service, keycloak, secrets_manager):
        """Every deployment that changes the initializer runs ``initialize`` on the live realm.

        Its hardening switches off the service account of every client it does not know;
        a service identity is nothing but a service account.
        """
        one = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        service.handler({"action": "add-service-identity", "name": "probe2"}, None)
        _verify(service, one["principal"])
        service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)
        secret_before = secrets_manager.values[SERVICE_SECRET]
        control_before = dict(_control(service, one["principal"]))
        internal_id = keycloak.client("coa-mcp-service-launchpad")["id"]
        keycloak_secret_before = keycloak.client_secrets[internal_id]

        # A setting changed by hand on a service client is put back by the same run.
        keycloak.client("coa-mcp-service-probe2")["directAccessGrantsEnabled"] = True
        keycloak.client("coa-mcp-service-probe2")["standardFlowEnabled"] = True

        service.handler({"action": "initialize"}, None)
        assert service.handler(_cfn("Update"), None)["Status"] == "SUCCESS"
        # The principal is the same one: the service account was never switched off in between
        # (the fake, like the server, mints a new one when it is switched off and on again).
        assert (
            service.handler({"action": "add-service-identity", "name": "launchpad"}, None)["principal"]
            == (one["principal"])
        )

        enabled, disabled = keycloak.client("coa-mcp-service-launchpad"), keycloak.client("coa-mcp-service-probe2")
        for client in (enabled, disabled):
            assert client["serviceAccountsEnabled"] is True
            assert client["publicClient"] is False
            assert client["directAccessGrantsEnabled"] is False
            assert client["standardFlowEnabled"] is False
        assert enabled["enabled"] is True
        assert disabled["enabled"] is False
        assert enabled["id"] == internal_id
        assert keycloak.service_accounts[internal_id] == one["principal"]
        assert keycloak.client_secrets[internal_id] == keycloak_secret_before
        assert secrets_manager.values[SERVICE_SECRET] == secret_before
        assert _control(service, one["principal"]) == control_before
        # The built-in clients are still hardened.
        assert keycloak.client("admin-cli")["enabled"] is False
        assert keycloak.client("account")["serviceAccountsEnabled"] is False

    def test_a_client_that_only_looks_like_a_service_identity_is_hardened_like_any_other(self, service, keycloak):
        keycloak._add_client(
            "platform",
            {
                "clientId": "coa-mcp-service-Not_A_Name",
                "enabled": True,
                "serviceAccountsEnabled": True,
                "directAccessGrantsEnabled": True,
            },
        )
        service.handler({"action": "initialize"}, None)
        stray = keycloak.client("coa-mcp-service-Not_A_Name")
        assert stray["serviceAccountsEnabled"] is False
        assert stray["directAccessGrantsEnabled"] is False

    def test_the_fake_gives_a_new_principal_when_a_service_account_is_switched_off_and_on(self, service, keycloak):
        """What makes the exemption in ``initialize`` matter, shown on the fake itself."""
        first = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        client = keycloak.client("coa-mcp-service-launchpad")
        admin = service.idp_init.KeycloakAdmin(service._config())
        admin.request("PUT", f"/platform/clients/{client['id']}", {**client, "serviceAccountsEnabled": False})
        admin.request("PUT", f"/platform/clients/{client['id']}", {**client, "serviceAccountsEnabled": True})
        second = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        assert second["principal"] != first["principal"]

    def test_two_identities_are_separate(self, service, keycloak, secrets_manager):
        one = service.handler({"action": "add-service-identity", "name": "launchpad"}, None)
        two = service.handler({"action": "add-service-identity", "name": "probe2"}, None)
        assert one["principal"] != two["principal"]
        assert two["credentialsSecretName"] == "coa-dev-idp/service/probe2"
        _verify(service, one["principal"])
        service.handler({"action": "enable-service-identity", "name": "launchpad"}, None)
        service.handler({"action": "disable-service-identity", "name": "probe2"}, None)
        assert keycloak.client("coa-mcp-service-launchpad")["enabled"] is True
        assert _enabled(service, one["principal"]) is True
        assert _enabled(service, two["principal"]) is False
